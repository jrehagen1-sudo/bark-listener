package com.barkmeter.listener

import kotlin.math.max

/*
 * Pure detection logic, ported line for line from the web Listener (index.html)
 * so the app logs and records exactly like the web version. Unit-tested in src/test.
 */

class EngineConfig(
    @field:Volatile var threshold: Double = 0.35,
    @field:Volatile var gapSeconds: Double = 60.0,
    @field:Volatile var minBarks: Int = 2,
    @field:Volatile var sustainedMinutes: Double = 5.0,
    @field:Volatile var frameSec: Double = 1.024
)

data class Episode(
    val start: Long,
    val end: Long,
    val durationMin: Double,
    val barkSeconds: Long,
    val barks: Int,
    val peakConf: Double,
    val avgConf: Double,
    val peakDb: Double,
    val sustained: Boolean,
    val loggable: Boolean
)

/** Groups ~1-second detection frames into episodes. */
class BarkEngine(
    val cfg: EngineConfig,
    private val onStart: (Long) -> Unit = {},
    private val onEnd: (Episode) -> Unit = {}
) {
    private class Ep(val start: Long, var last: Long) {
        var barks = 0
        var sumConf = 0.0
        var peakConf = 0.0
        var peakDb = -120.0
    }

    private var ep: Ep? = null
    val active: Boolean get() = ep != null

    /** t = epoch ms at the start of the frame, score = 0..1, db = dBFS level */
    fun feed(t: Long, score: Double, db: Double) {
        val frameMs = cfg.frameSec * 1000
        ep?.let { if (t - it.last >= cfg.gapSeconds * 1000) finish() }
        if (score >= cfg.threshold) {
            var e = ep
            if (e == null) {
                e = Ep(t, t + frameMs.toLong())
                ep = e
                onStart(t)
            }
            e.last = t + frameMs.toLong()
            e.barks += 1
            e.sumConf += score
            e.peakConf = max(e.peakConf, score)
            if (db.isFinite()) e.peakDb = max(e.peakDb, db)
        }
    }

    /** Ends the current episode (on a silence gap or when monitoring stops). */
    fun finish(): Episode? {
        val e = ep ?: return null
        ep = null
        val durMs = max(0L, e.last - e.start)
        val out = Episode(
            start = e.start,
            end = e.last,
            durationMin = durMs / 60000.0,
            barkSeconds = Math.round(e.barks * cfg.frameSec),
            barks = e.barks,
            peakConf = e.peakConf,
            avgConf = if (e.barks > 0) e.sumConf / e.barks else 0.0,
            peakDb = e.peakDb,
            sustained = durMs >= cfg.sustainedMinutes * 60000,
            loggable = e.barks >= cfg.minBarks
        )
        onEnd(out)
        return out
    }

    /** Duration of the running episode in ms (0 when idle). */
    fun runningMs(now: Long): Long = ep?.let { max(0L, now - it.start) } ?: 0L
}

/**
 * Recording rules: start once startSec seconds of barking have been heard (those seconds are
 * not recorded); stop after stopSec seconds with no bark. Bark seconds reset when a quiet gap
 * of stopSec passes before recording starts. feed() returns START, STOP or null.
 */
class RecGate(startSec: Int, stopSec: Int) {
    enum class Action { START, STOP }

    private val startMs = startSec * 1000L
    private val stopMs = stopSec * 1000L
    var recording = false
        private set
    private var barkMs = 0L
    private var lastBark: Long? = null

    fun reset() {
        recording = false; barkMs = 0L; lastBark = null
    }

    fun feed(t: Long, isBark: Boolean, frameMs: Long): Action? {
        val lb = lastBark
        if (isBark) {
            if (lb != null && t - lb >= stopMs) barkMs = 0L
            lastBark = t + frameMs
            if (!recording) {
                barkMs += frameMs
                if (barkMs >= startMs) {
                    recording = true; return Action.START
                }
            }
            return null
        }
        if (lb != null && t + frameMs - lb >= stopMs) {
            barkMs = 0L
            if (recording) {
                recording = false; return Action.STOP
            }
        }
        return null
    }
}

/** Keeps only the first and the last recording file of an episode. */
class ClipKeeper<T> {
    var active = false
        private set
    private var first: T? = null
    private var last: T? = null

    fun begin() {
        active = true; first = null; last = null
    }

    /** Adds one finished recording file. Returns a file that is no longer kept (to delete), if any. */
    fun add(seg: T): T? {
        if (!active) return seg
        if (first == null) {
            first = seg; return null
        }
        val dropped = last
        last = seg
        return dropped
    }

    /** Returns the files to keep (first and last) and goes idle. */
    fun end(): List<T> {
        val keep = listOfNotNull(first, last)
        active = false; first = null; last = null
        return keep
    }
}

/**
 * Human-voice check for one frame. Recordings must never keep people talking (California requires
 * every party's consent to record a confidential conversation), so any frame where the detector hears
 * a voice is muted in the recording. The threshold is low on purpose: muting a bark is cheaper than
 * keeping a sentence.
 */
object Voice {
    const val THRESHOLD = 0.10

    private val VOICE_LABELS = setOf(
        "Speech", "Male speech, man speaking", "Female speech, woman speaking", "Child speech, kid speaking",
        "Conversation", "Narration, monologue", "Babbling", "Speech synthesizer", "Whispering",
        "Shout", "Bellow", "Yell", "Children shouting", "Screaming", "Whoop",
        "Singing", "Male singing", "Female singing", "Child singing", "Choir", "Rapping", "Humming",
        "Chant", "Laughter", "Giggle", "Chuckle, chortle", "Crying, sobbing"
    )

    /** Highest voice score in the frame and its label. */
    fun score(categories: List<Pair<String, Double>>): Pair<Double, String> {
        var best = 0.0
        var name = ""
        for ((n, s) in categories) if (n in VOICE_LABELS && s > best) {
            best = s; name = n
        }
        return best to name
    }

    fun heard(categories: List<Pair<String, Double>>): Boolean = score(categories).first >= THRESHOLD
}

/**
 * Holds each recorded frame back by one frame so a voice heard in the frame before or after also
 * mutes it (speech that starts or ends between frames is not kept). push() hands the held frame to
 * [out] as (samples, muted) when it belonged to a recording, then holds the new frame.
 */
class SpeechMute(frame: Int) {
    private val held = ShortArray(frame)
    private var heldCount = 0
    private var heldVoice = false
    private var heldWritable = false
    private var prevVoice = false
    var mutedFrames = 0L
        private set

    fun reset() {
        heldCount = 0; heldVoice = false; heldWritable = false; prevVoice = false
    }

    /** voice = a voice was heard in [pcm]; writable = this frame belongs to an open recording. */
    fun push(pcm: ShortArray, count: Int, voice: Boolean, writable: Boolean, out: (ShortArray, Int, Boolean) -> Unit) {
        emit(prevVoice || heldVoice || voice, out)
        prevVoice = heldVoice
        System.arraycopy(pcm, 0, held, 0, count)
        heldCount = count
        heldVoice = voice
        heldWritable = writable
    }

    /** Hands over the held frame now (before a recording file closes). */
    fun flush(out: (ShortArray, Int, Boolean) -> Unit) = emit(prevVoice || heldVoice, out)

    private fun emit(mute: Boolean, out: (ShortArray, Int, Boolean) -> Unit) {
        if (!heldWritable || heldCount == 0) return
        heldWritable = false
        if (mute) {
            java.util.Arrays.fill(held, 0, heldCount, 0.toShort()); mutedFrames++
        }
        out(held, heldCount, mute)
    }
}

/**
 * Volume boost for the detector: raises quiet frames so their loudest point reaches about half of
 * full scale, by at most maxGain (20x = 26 dB) so background hiss is not blown up.
 * Changes [samples] in place and returns the gain used.
 */
object Boost {
    const val MAX_GAIN = 20.0
    private const val TARGET_PEAK = 0.5

    fun apply(samples: FloatArray, maxGain: Double = MAX_GAIN): Double {
        var peak = 0f
        for (v in samples) {
            val a = if (v < 0) -v else v
            if (a > peak) peak = a
        }
        if (peak <= 0f) return 1.0
        val g = (TARGET_PEAK / peak).coerceIn(1.0, maxGain)
        if (g > 1.0) {
            val gf = g.toFloat()
            for (i in samples.indices) samples[i] *= gf
        }
        return g
    }
}

/**
 * Bark score for one frame. A frame counts only when a bark label is the strongest sound in it:
 * if talking, music, a vehicle, a siren or anything else scores higher, the frame is not a bark.
 */
object BarkScore {
    // Only these count as barking. Generic labels like "Dog" or "Growling" also fire on voices, TV and engines.
    private val BARK_LABELS = mapOf("Bark" to 1.0, "Bow-wow" to 1.0, "Yip" to 0.9, "Howl" to 0.8)

    // Dog-related labels that may score alongside a bark without counting against it.
    private val DOG_FAMILY = setOf(
        "Bark", "Bow-wow", "Yip", "Howl", "Dog", "Growling", "Whimper (dog)", "Animal",
        "Domestic animals, pets", "Canidae, dogs, wolves"
    )

    data class Result(
        val bark: Double, val raw: Double, val rejected: Boolean,
        val otherName: String, val top: String, val topScore: Double
    )

    fun score(categories: List<Pair<String, Double>>): Result {
        var bark = 0.0
        var other = 0.0
        var otherName = ""
        var top = ""
        var topScore = 0.0
        for ((name, s) in categories) {
            if (s > topScore) {
                topScore = s; top = name
            }
            val w = BARK_LABELS[name]
            if (w != null) bark = max(bark, s * w)
            else if (name !in DOG_FAMILY && s > other) {
                other = s; otherName = name
            }
        }
        val rejected = bark > 0 && other > bark
        return Result(if (rejected) 0.0 else bark, bark, rejected, otherName, top, topScore)
    }
}
