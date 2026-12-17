package com.barkmeter.listener

import android.content.Context
import android.content.Intent
import android.hardware.Sensor
import android.hardware.SensorEvent
import android.hardware.SensorEventListener
import android.hardware.SensorManager
import android.os.Handler
import android.os.HandlerThread
import android.os.PowerManager
import android.os.SystemClock
import android.provider.Settings

/**
 * Wave to wake: while listening, a hand passed over the proximity sensor (near, then away
 * within 1.5 s) turns the sleeping screen on and shows the live meter. Something that rests
 * in front of the sensor (a curtain) never counts, because it has to move away again quickly.
 */
class WaveWaker(private val ctx: Context) : SensorEventListener {

    companion object {
        private const val WAVE_MS = 1500L      // near → away within this long counts as a wave
        private const val COOLDOWN_MS = 4000L  // ignore further waves for a moment after waking

        /** Set just before the app is opened by a wave, so the app turns the screen on itself. */
        @Volatile var pending = false
    }

    private val sm = ctx.getSystemService(Context.SENSOR_SERVICE) as SensorManager
    private val pm = ctx.getSystemService(Context.POWER_SERVICE) as PowerManager
    private var thread: HandlerThread? = null
    private var nearAt = 0L
    private var lastWake = 0L

    fun start() {
        if (thread != null) return
        val sensor = sm.getDefaultSensor(Sensor.TYPE_PROXIMITY, true) ?: sm.getDefaultSensor(Sensor.TYPE_PROXIMITY)
        if (sensor == null) {
            Live.log("No proximity sensor, so wave to wake is off"); return
        }
        val t = HandlerThread("wave").apply { start() }
        thread = t
        sm.registerListener(this, sensor, SensorManager.SENSOR_DELAY_NORMAL, Handler(t.looper))
        Live.log("Wave to wake on (" + sensor.name + if (sensor.isWakeUpSensor) ", wake-up)" else ")")
    }

    fun stop() {
        try { sm.unregisterListener(this) } catch (_: Exception) {}
        thread?.quitSafely()
        thread = null
    }

    override fun onAccuracyChanged(sensor: Sensor?, accuracy: Int) {}

    override fun onSensorChanged(e: SensorEvent) {
        val near = e.values[0] < minOf(e.sensor.maximumRange, 5f)
        val now = SystemClock.elapsedRealtime()
        if (near) {
            nearAt = now; return
        }
        val wasWave = nearAt > 0 && now - nearAt <= WAVE_MS
        nearAt = 0
        if (!wasWave) return
        Live.log("Wave seen, screen " + if (pm.isInteractive) "on" else "off")
        if (pm.isInteractive || now - lastWake < COOLDOWN_MS) return
        lastWake = now
        wake()
    }

    private fun wake() {
        // Older Android turns the screen on with this; newer Android may need the app instead.
        try {
            @Suppress("DEPRECATION")
            pm.newWakeLock(
                PowerManager.SCREEN_BRIGHT_WAKE_LOCK or PowerManager.ACQUIRE_CAUSES_WAKEUP or PowerManager.ON_AFTER_RELEASE,
                "BarkMeter:wave"
            ).acquire(3000)
        } catch (_: Exception) {
        }
        // Show the live meter (allowed from the background when "Display over other apps" is on).
        if (Settings.canDrawOverlays(ctx)) {
            pending = true
            try {
                ctx.startActivity(Intent(ctx, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
            } catch (_: Exception) {
                pending = false
            }
        }
    }
}
