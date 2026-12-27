package com.barkmeter.listener

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class EngineTest {
    private val frame = 1024L

    /** Feeds one frame per second-ish: true = bark frame. */
    private fun run(engine: BarkEngine, pattern: List<Boolean>, t0: Long = 1_000_000L): Long {
        var t = t0
        for (b in pattern) {
            engine.feed(t, if (b) 0.9 else 0.0, -30.0); t += frame
        }
        return t
    }

    @Test
    fun episodeEndsAfterGapAndCountsBarks() {
        val ends = mutableListOf<Episode>()
        val e = BarkEngine(EngineConfig(threshold = 0.25, gapSeconds = 60.0, minBarks = 3, sustainedMinutes = 5.0), onEnd = { ends += it })
        run(e, List(10) { true } + List(70) { false })
        assertEquals(1, ends.size)
        val ep = ends[0]
        assertEquals(10, ep.barks)
        assertEquals(10L * frame, ep.end - ep.start)
        assertEquals(Math.round(10 * 1.024), ep.barkSeconds)
        assertTrue(ep.loggable)
        assertFalse(ep.sustained)
        assertFalse(e.active)
    }

    @Test
    fun shortDetectionNotLoggable() {
        val e = BarkEngine(EngineConfig(minBarks = 3))
        run(e, listOf(true, true))
        val ep = e.finish()!!
        assertFalse(ep.loggable)
    }

    @Test
    fun sustainedAfterFiveMinutes() {
        val e = BarkEngine(EngineConfig(threshold = 0.25, gapSeconds = 60.0, sustainedMinutes = 5.0))
        // bark every 30 s for 6 minutes: stays one episode because gaps < 60 s
        val pattern = (0 until 360).map { it % 30 == 0 }
        run(e, pattern)
        val ep = e.finish()!!
        assertTrue(ep.sustained)
        assertEquals(12, ep.barks)
    }

    @Test
    fun gateStartsAfterTenSecondsAndStopsAfterThirtyQuiet() {
        val g = RecGate(10, 30)
        var t = 0L
        val actions = mutableListOf<Pair<Int, RecGate.Action>>()
        val pattern = List(15) { true } + List(40) { false }
        pattern.forEachIndexed { i, b ->
            g.feed(t, b, frame)?.let { actions += i to it }; t += frame
        }
        // 10 frames of 1.024 s = 10.24 s >= 10 s -> starts on the 10th bark frame (index 9)
        assertEquals(RecGate.Action.START, actions[0].second)
        assertEquals(9, actions[0].first)
        assertEquals(RecGate.Action.STOP, actions[1].second)
        assertEquals(2, actions.size)
    }

    @Test
    fun gateWithZeroStartOpensOnFirstBarkEachTime() {
        val g = RecGate(0, 30)
        var t = 0L
        assertEquals(RecGate.Action.START, g.feed(t, true, frame)); t += frame
        var stop: RecGate.Action? = null
        repeat(35) { g.feed(t, false, frame)?.let { stop = it }; t += frame }
        assertEquals(RecGate.Action.STOP, stop)
        assertEquals(RecGate.Action.START, g.feed(t, true, frame))   // a lone bark 36 s later opens a new stretch
    }

    @Test
    fun gateResetsBarkCountAfterLongQuiet() {
        val g = RecGate(10, 30)
        var t = 0L
        repeat(8) { assertNull(g.feed(t, true, frame)); t += frame }
        repeat(35) { g.feed(t, false, frame); t += frame }
        repeat(9) { assertNull(g.feed(t, true, frame)); t += frame }   // count restarted: 9.2 s heard
        assertEquals(RecGate.Action.START, g.feed(t, true, frame))       // 10.24 s
    }

    @Test
    fun scoreRejectsWhenOtherSoundLouder() {
        val r = BarkScore.score(listOf("Bark" to 0.6, "Music" to 0.7, "Dog" to 0.9))
        assertEquals(0.0, r.bark, 0.0)
        assertTrue(r.rejected)
        assertEquals("Music", r.otherName)
        assertEquals("Dog", r.top)
        // A voice label doesn't cancel a bark (but the frame is still muted).
        val v = listOf("Bark" to 0.6, "Speech" to 0.7, "Dog" to 0.9)
        assertEquals(0.6, BarkScore.score(v).bark, 0.0)
        assertTrue(Voice.heard(v))
    }

    @Test
    fun scoreWeightsLabels() {
        val r = BarkScore.score(listOf("Yip" to 0.5, "Howl" to 0.5, "Animal" to 0.99, "Speech" to 0.1))
        assertEquals(0.45, r.bark, 1e-9)
        assertFalse(r.rejected)
    }
}

class BoostTest {
    @Test
    fun raisesQuietSoundUpToTwentyTimes() {
        val quiet = FloatArray(100) { if (it % 2 == 0) 0.001f else -0.001f }
        assertEquals(20.0, Boost.apply(quiet), 1e-9)
        assertEquals(0.02f, quiet[0], 1e-6f)
    }

    @Test
    fun bringsPeakToHalfScale() {
        val s = FloatArray(10) { 0f }.also { it[3] = -0.1f }
        assertEquals(5.0, Boost.apply(s), 1e-6)
        assertEquals(-0.5f, s[3], 1e-6f)
    }

    @Test
    fun leavesLoudSoundAlone() {
        val loud = floatArrayOf(0.9f, -0.7f)
        assertEquals(1.0, Boost.apply(loud), 0.0)
        assertEquals(0.9f, loud[0], 0f)
    }

    @Test
    fun silenceUnchanged() {
        assertEquals(1.0, Boost.apply(FloatArray(5)), 0.0)
    }

    /* ---------------------------------------------------------------- voice muting */

    private fun frameOf(v: Short) = ShortArray(4) { v }

    /** Pushes frames (value, voice) all inside a recording; returns (value written, muted) per frame. */
    private fun mutePattern(voices: List<Boolean>): List<Pair<Short, Boolean>> {
        val m = SpeechMute(4)
        val out = mutableListOf<Pair<Short, Boolean>>()
        val sink = SpeechMute.Out { p, n, muted, _, _ -> assertEquals(4, n); out += p[0] to muted }
        voices.forEachIndexed { i, v -> m.push(frameOf((i + 1).toShort()), 4, v, true, false, i.toLong(), sink) }
        m.flush(sink)
        return out
    }

    @Test
    fun voiceHeardMatchesSpeechLabelsOnly() {
        assertTrue(Voice.heard(listOf("Bark" to 0.8, "Speech" to 0.3)))
        assertTrue(Voice.heard(listOf("Conversation" to 0.12)))
        assertFalse(Voice.heard(listOf("Bark" to 0.9, "Dog" to 0.7, "Speech" to 0.05)))
        assertFalse(Voice.heard(listOf("Music" to 0.9, "Vehicle" to 0.5)))
    }

    @Test
    fun quietFramesPassThroughInOrder() {
        val out = mutePattern(List(4) { false })
        assertEquals(listOf<Short>(1, 2, 3, 4), out.map { it.first })
        assertTrue(out.none { it.second })
    }

    @Test
    fun voiceMutesItsFrameAndBothNeighbours() {
        val out = mutePattern(listOf(false, false, true, false, false))
        assertEquals(listOf(false, true, true, true, false), out.map { it.second })
        assertEquals(listOf<Short>(1, 0, 0, 0, 5), out.map { it.first })
    }

    @Test
    fun voiceInLastFrameMutesItOnFlush() {
        val out = mutePattern(listOf(false, false, true))
        assertEquals(listOf(false, true, true), out.map { it.second })
    }

    @Test
    fun framesOutsideARecordingAreNotWritten() {
        val m = SpeechMute(4)
        val out = mutableListOf<Short>()
        val sink = SpeechMute.Out { p, _, _, _, _ -> out += p[0] }
        m.push(frameOf(1), 4, false, false, false, 1, sink)
        m.push(frameOf(2), 4, false, true, false, 2, sink)
        m.push(frameOf(3), 4, false, true, false, 3, sink)
        m.flush(sink)
        m.flush(sink)   // a second flush must not write the frame twice
        assertEquals(listOf<Short>(2, 3), out)
    }

    /* ---------------------------------------------------------------- first / last 5 min of barking */

    private class FakeClip(val index: Int, val startMs: Long) : ClipOut {
        val frames = mutableListOf<Short>()
        override fun write(pcm: ShortArray, count: Int) { frames += pcm[0] }
        override fun close() = frames.isNotEmpty()
    }

    /** keep = frames per file; pattern chars: B = bark, q = quiet, | = recording stretch stopped. */
    private fun record(pattern: String, keep: Int = 3, pad: Int = 1): List<FakeClip> {
        val r = BarkRecorder(keep, pad, { i, t -> FakeClip(i, t) })
        var n: Short = 0
        for (c in pattern) when (c) {
            '|' -> r.endStretch()
            else -> { n++; r.frame(n.toLong(), ShortArray(2) { n }, 2, c == 'B') }
        }
        var out: List<FakeClip> = emptyList()
        r.finish { out = it }
        return out
    }

    @Test
    fun shortEpisodeMakesOneFileWithoutQuietTail() {
        val out = record("BBqqq|")          // frames 1..5; tail 3,4,5 dropped except 1 pad frame
        assertEquals(1, out.size)
        assertEquals(listOf<Short>(1, 2, 3), out[0].frames)
    }

    @Test
    fun keepsFirstAndLastBarkingWithoutOverlap() {
        // 8 bark frames, keep 3: first = 1,2,3; last = 7,8 + 1 pad frame (9); 4,5,6 dropped
        val out = record("BBBBBBBBqqqq|")
        assertEquals(2, out.size)
        assertEquals(listOf<Short>(1, 2, 3), out[0].frames)
        assertEquals(listOf<Short>(7, 8, 9), out[1].frames)
        assertEquals(1, out[0].index); assertEquals(2, out[1].index)
        assertEquals(7L, out[1].startMs)
    }

    @Test
    fun lastFileNeverRepeatsTheFirst() {
        val out = record("BBBBqq|")          // first = 1,2,3; last gets only 4 + pad 5
        assertEquals(listOf<Short>(1, 2, 3), out[0].frames)
        assertEquals(listOf<Short>(4, 5), out[1].frames)
    }

    @Test
    fun quietInsideBarkingIsKept() {
        val out = record("BqBqqB|", keep = 10)
        assertEquals(listOf<Short>(1, 2, 3, 4, 5, 6), out[0].frames)
    }

    @Test
    fun tailEndingInQuietIsTrimmedAtFinishToo() {
        val out = record("BBqqqq", keep = 10)   // episode ends without a stretch stop
        assertEquals(listOf<Short>(1, 2, 3), out[0].frames)
    }

    /* ---------------------------------------------------------------- 4 barks within 10 s */

    /** Feeds spikes at these times (ms), each in its own barking frame. */
    private fun patternOf(vararg ms: Long, bark: Boolean = true): BarkPattern {
        val p = BarkPattern()
        for (t in ms) p.feed(listOf(t), bark, t + 500)
        return p
    }

    @Test
    fun fourBarksInTenSecondsMeetThePattern() = assertTrue(patternOf(0, 3000, 6000, 10_000).met)

    @Test
    fun sparseOrTooFewBarksDoNot() {
        assertFalse(patternOf(0, 1000, 2000).met)
        assertFalse(patternOf(0, 3500, 7000, 10_500, 14_000, 17_500).met)
        assertFalse(patternOf(0, 1000, 2000, 3000, bark = false).met)
    }

    @Test
    fun spikesNeedNotEachBeRecognized() {
        val p = BarkPattern()
        for (t in longArrayOf(0, 1000, 2000)) p.feed(listOf(t), false, t + 500)
        assertFalse(p.met)
        p.reset()                                  // the episode opens at the first recognized bark
        p.feed(listOf(3000L), true, 3500)
        assertTrue(p.met)
        assertEquals(4, p.best)
    }

    @Test
    fun spikesLongBeforeOrAfterTheBarkDoNotCount() {
        val before = BarkPattern()
        for (t in longArrayOf(0, 1000, 2000, 3000)) before.feed(listOf(t), false, t + 500)
        before.feed(emptyList(), true, 14_000)
        assertFalse(before.met)
        val after = BarkPattern()
        after.feed(emptyList(), true, 1000)
        for (t in longArrayOf(20_000, 21_000, 22_000, 23_000)) after.feed(listOf(t), false, t + 500)
        assertFalse(after.met)
    }

    @Test
    fun resetStartsANewEpisode() {
        val p = patternOf(0, 1000, 2000, 3000)
        assertTrue(p.met)
        p.reset()
        assertFalse(p.met)
        p.feed(listOf(60_000L), true, 60_500)
        assertFalse(p.met)
    }

    /** Low hum with [n] short high-pitched bursts, 0.12 s each, one every [everySec]. */
    private fun bursts(n: Int, everySec: Double, sec: Int): Int {
        val d = SpikeDetector(16000)
        val frame = ShortArray(16384)
        var found = 0
        for (f in 0 until sec * 16000 / frame.size) {
            for (i in frame.indices) {
                val t = (f * frame.size + i) / 16000.0
                val k = ((t - 1) / everySec).toInt()
                val on = t >= 1 && k < n && (t - 1) - k * everySec < 0.12
                val v = 1000 * Math.sin(2 * Math.PI * 60 * t) + (if (on) 8000 * Math.sin(2 * Math.PI * 1500 * t) else 0.0)
                frame[i] = v.toInt().toShort()
            }
            found += d.feed(frame, frame.size).size
        }
        return found
    }

    @Test
    fun countsEachBurstOnce() {
        assertEquals(0, bursts(0, 1.0, 10))
        assertEquals(4, bursts(4, 0.5, 10))
        assertEquals(6, bursts(6, 1.3, 12))
    }
}
