package com.barkmeter.listener

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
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
        private const val CH_WAKE = "wave"
        private const val ID_WAKE = 3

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
        Live.log("Waking the screen")
        pending = true
        // 1) Older Android turns the screen on with this wake lock.
        try {
            @Suppress("DEPRECATION")
            pm.newWakeLock(
                PowerManager.SCREEN_BRIGHT_WAKE_LOCK or PowerManager.ACQUIRE_CAUSES_WAKEUP or PowerManager.ON_AFTER_RELEASE,
                "BarkMeter:wave"
            ).acquire(3000)
        } catch (_: Exception) {
        }
        // 2) A silent full-screen notification opens the app over a sleeping screen, the way alarm apps do.
        val nm = ctx.getSystemService(NotificationManager::class.java)
        try {
            nm.createNotificationChannel(NotificationChannel(CH_WAKE, "Wave to wake", NotificationManager.IMPORTANCE_HIGH).apply {
                description = "Turns the screen on when you wave over the phone"
                setSound(null, null); enableVibration(false)
            })
            val open = PendingIntent.getActivity(
                ctx, 3, Intent(ctx, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK),
                PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
            )
            val n = Notification.Builder(ctx, CH_WAKE)
                .setSmallIcon(R.drawable.ic_stat)
                .setContentTitle("Bark Meter")
                .setContentText("Showing the live meter")
                .setCategory(Notification.CATEGORY_ALARM)
                .setFullScreenIntent(open, true)
                .setContentIntent(open)
                .setAutoCancel(true)
                .build()
            nm.notify(ID_WAKE, n)
        } catch (_: Exception) {
        }
        // 3) Open the app directly as well (allowed when "Display over other apps" is on).
        if (Settings.canDrawOverlays(ctx)) {
            try {
                ctx.startActivity(Intent(ctx, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
            } catch (_: Exception) {
            }
        }
        val h = Handler(thread?.looper ?: return)
        h.postDelayed({
            Live.log(if (pm.isInteractive) "Screen woke" else "Screen stayed off")
        }, 2000)
        h.postDelayed({
            try { nm.cancel(ID_WAKE) } catch (_: Exception) {}
            pending = false
        }, 8000)
    }
}
