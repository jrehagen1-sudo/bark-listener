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
    fun gateResetsBarkCountAfterLongQuiet() {
        val g = RecGate(10, 30)
        var t = 0L
        repeat(8) { assertNull(g.feed(t, true, frame)); t += frame }
        repeat(35) { g.feed(t, false, frame); t += frame }
        repeat(9) { assertNull(g.feed(t, true, frame)); t += frame }   // count restarted: 9.2 s heard
        assertEquals(RecGate.Action.START, g.feed(t, true, frame))       // 10.24 s
    }

    @Test
    fun keeperKeepsFirstAndLast() {
        val k = ClipKeeper<String>()
        k.begin()
        assertNull(k.add("a"))
        assertNull(k.add("b"))
        assertEquals("b", k.add("c"))
        assertEquals("c", k.add("d"))
        assertEquals(listOf("a", "d"), k.end())
        assertFalse(k.active)
        assertEquals("x", k.add("x"))   // not active: caller deletes it
    }

    @Test
    fun scoreRejectsWhenOtherSoundLouder() {
        val r = BarkScore.score(listOf("Bark" to 0.6, "Speech" to 0.7, "Dog" to 0.9))
        assertEquals(0.0, r.bark, 0.0)
        assertTrue(r.rejected)
        assertEquals("Speech", r.otherName)
        assertEquals("Dog", r.top)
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
}
