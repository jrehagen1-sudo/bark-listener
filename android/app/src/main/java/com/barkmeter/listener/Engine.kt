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

/** One recording file. AacWriter implements it; tests use a fake. */
interface ClipOut {
    fun write(pcm: ShortArray, count: Int)
    /** Finishes the file; false if nothing usable was written (the file is then gone). */
    fun close(): Boolean
}

/**
 * Keeps two recordings per episode: the first 5 minutes of barking and the last 5 minutes of barking.
 * Frames come in while a recording stretch is open (after the 10 s start rule). Quiet frames are held
 * back and only kept if barking resumes, so a file never ends with the 30 s quiet tail (just [padFrames]
 * of it). The last 5 minutes are kept in memory (about 10 MB) and written when the episode ends, without
 * repeating anything already in the first file.
 */
class BarkRecorder<C : ClipOut>(
    private val keepFrames: Int,
    private val padFrames: Int,
    /** Opens file 1 or 2; startMs is the time of its first frame. */
    private val newFile: (index: Int, startMs: Long) -> C,
    /** Runs the slow part (writing the last file) off the listening thread. */
    private val background: (() -> Unit) -> Unit = { it() }
) {
    private class Frame(val t: Long, val pcm: ShortArray, val count: Int) { var seq = 0L }

    private var first: C? = null
    private var firstCount = 0
    private var firstDone: C? = null
    private var firstLastSeq = 0L
    private var seq = 0L
    private val ring = ArrayDeque<Frame>()
    private val pending = ArrayList<Frame>()
    private var finished = false

    /** One frame inside a recording stretch. bark = the detector counted this frame as barking. */
    fun frame(t: Long, pcm: ShortArray, count: Int, bark: Boolean) {
        if (finished) return
        val f = Frame(t, pcm.copyOf(count), count)
        if (bark) {
            pending.forEach { commit(it) }
            pending.clear()
            commit(f)
        } else {
            pending.add(f)
            if (pending.size > 600) endStretch()   // safety: never hold more than ~10 min of quiet
        }
    }

    /** The recording stretch stopped (30 s of quiet): drop the quiet tail except [padFrames]. */
    fun endStretch() {
        for (i in 0 until minOf(padFrames, pending.size)) commit(pending[i])
        pending.clear()
    }

    /** Ends the episode. [done] gets the kept files (first, then last), possibly on another thread. */
    fun finish(done: (List<C>) -> Unit) {
        if (finished) return
        endStretch()
        finished = true
        val kept = ArrayList<C>()
        first?.let { if (it.close()) kept.add(it) }
        first = null
        firstDone?.let { kept.add(it) }
        val tail = if (firstDone != null) ring.filter { it.seq > firstLastSeq } else emptyList()
        ring.clear()
        if (tail.isEmpty()) {
            done(kept); return
        }
        background {
            try {
                val last = newFile(2, tail[0].t)
                tail.forEach { last.write(it.pcm, it.count) }
                if (last.close()) kept.add(last)
            } catch (_: Exception) {
            }
            done(kept)
        }
    }

    private fun commit(f: Frame) {
        f.seq = ++seq
        if (firstDone == null) {
            val out = first ?: newFile(1, f.t).also { first = it }
            out.write(f.pcm, f.count)
            if (++firstCount >= keepFrames) {
                first = null
                if (out.close()) firstDone = out
                firstLastSeq = f.seq
                if (firstDone == null) firstCount = 0   // file failed: start another first file
            }
        }
        ring.addLast(f)
        while (ring.size > keepFrames) ring.removeFirst()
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
 * [out] as (samples, count, muted, bark, time) when it belonged to a recording, then holds the new frame.
 */
class SpeechMute(frame: Int) {
    fun interface Out {
        fun frame(pcm: ShortArray, count: Int, muted: Boolean, bark: Boolean, t: Long)
    }

    private val held = ShortArray(frame)
    private var heldCount = 0
    private var heldVoice = false
    private var heldWritable = false
    private var heldBark = false
    private var heldT = 0L
    private var prevVoice = false
    var mutedFrames = 0L
        private set

    fun reset() {
        heldCount = 0; heldVoice = false; heldWritable = false; prevVoice = false
    }

    /** voice = a voice was heard in [pcm]; writable = this frame belongs to an open recording. */
    fun push(pcm: ShortArray, count: Int, voice: Boolean, writable: Boolean, bark: Boolean, t: Long, out: Out) {
        emit(prevVoice || heldVoice || voice, out)
        prevVoice = heldVoice
        System.arraycopy(pcm, 0, held, 0, count)
        heldCount = count
        heldVoice = voice
        heldWritable = writable
        heldBark = bark
        heldT = t
    }

    /** Hands over the held frame now (before a recording stretch or episode ends). */
    fun flush(out: Out) = emit(prevVoice || heldVoice, out)

    private fun emit(mute: Boolean, out: Out) {
        if (!heldWritable || heldCount == 0) return
        heldWritable = false
        if (mute) {
            java.util.Arrays.fill(held, 0, heldCount, 0.toShort()); mutedFrames++
        }
        out.frame(held, heldCount, mute, heldBark, heldT)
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
