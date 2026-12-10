package com.barkmeter.listener

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.os.Build
import android.provider.Settings
import org.json.JSONObject
import java.io.File
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL
import java.text.SimpleDateFormat
import java.util.ArrayDeque
import java.util.Date
import java.util.Locale

const val BASE_URL = "https://app.barkmeter.com"

/* ---------------------------------------------------------------- saved settings */

class Prefs(ctx: Context) {
    private val sp = ctx.getSharedPreferences("barkmeter", Context.MODE_PRIVATE)

    var token: String?
        get() = sp.getString("token", null)
        set(v) = sp.edit().putString("token", v).apply()
    var email: String
        get() = sp.getString("email", "") ?: ""
        set(v) = sp.edit().putString("email", v).apply()
    var name: String
        get() = sp.getString("name", "") ?: ""
        set(v) = sp.edit().putString("name", v).apply()
    var device: String
        get() = sp.getString("device", null) ?: ("Android " + Build.MODEL)
        set(v) = sp.edit().putString("device", v).apply()
    /** True while the user wants listening on; used to resume after a restart. */
    var wantRunning: Boolean
        get() = sp.getBoolean("wantRunning", false)
        set(v) = sp.edit().putBoolean("wantRunning", v).apply()
    var sessionId: String?
        get() = sp.getString("sessionId", null)
        set(v) = sp.edit().putString("sessionId", v).apply()

    /** Last detector settings from the server (threshold etc.), used when starting offline. */
    var settings: JSONObject?
        get() = sp.getString("settings", null)?.let { try { JSONObject(it) } catch (e: Exception) { null } }
        set(v) = sp.edit().putString("settings", v?.toString()).apply()

    /** Microphone mode: 0 = standard (default, what Chrome uses), 1 = voice recognition, 2 = unprocessed. */
    var micMode: Int
        get() = sp.getInt("micMode", 0)
        set(v) = sp.edit().putInt("micMode", v).apply()

    /** Turns quiet sound up before the detector hears it (recordings are not changed). */
    var boost: Boolean
        get() = sp.getBoolean("boost", true)
        set(v) = sp.edit().putBoolean("boost", v).apply()

    val linked: Boolean get() = !token.isNullOrEmpty()

    fun unlink() {
        sp.edit().remove("token").remove("email").remove("name").remove("sessionId").putBoolean("wantRunning", false).apply()
    }
}

/* ---------------------------------------------------------------- server calls */

/** The server answered with ok:false (a real refusal, not a network problem). */
class ServerError(message: String) : Exception(message)

object Api {
    /** POST JSON to the Bark Meter server. Throws IOException for network trouble, ServerError for refusals. */
    fun post(path: String, body: JSONObject, token: String?): Any? {
        val c = URL(BASE_URL + path).openConnection() as HttpURLConnection
        try {
            c.requestMethod = "POST"
            c.connectTimeout = 20_000
            c.readTimeout = 90_000
            c.doOutput = true
            c.setRequestProperty("Content-Type", "text/plain;charset=utf-8")
            if (token != null) c.setRequestProperty("Cookie", "bm_s=$token")
            c.outputStream.use { it.write(body.toString().toByteArray(Charsets.UTF_8)) }
            val code = c.responseCode
            val text = (if (code < 400) c.inputStream else c.errorStream)?.bufferedReader()?.use { it.readText() } ?: ""
            val j = try { JSONObject(text) } catch (e: Exception) { throw IOException("Server problem (HTTP $code)") }
            if (!j.optBoolean("ok")) throw ServerError(j.optString("error", "Request failed"))
            return j.opt("result")
        } finally {
            c.disconnect()
        }
    }

    /** Same actions the web Listener uses (settings, start, heartbeat, stop, episode, clip). */
    fun rpc(token: String, action: String, extra: JSONObject = JSONObject()): Any? =
        post("/api/rpc", extra.put("action", action), token)
}

/* ---------------------------------------------------------------- upload queue on disk */

/** Jobs waiting to be uploaded, one JSON file each, so nothing is lost if the phone is offline or restarts. */
class Outbox(ctx: Context) {
    private val dir = File(ctx.filesDir, "outbox").apply { mkdirs() }
    private var seq = 0

    @Synchronized
    fun add(job: JSONObject) {
        val f = File(dir, String.format(Locale.US, "%013d-%04d.json", System.currentTimeMillis(), (seq++) % 10000))
        val tmp = File(dir, f.name + ".tmp")
        tmp.writeText(job.toString())
        tmp.renameTo(f)
    }

    fun list(): List<File> = (dir.listFiles { f -> f.name.endsWith(".json") } ?: emptyArray()).sortedBy { it.name }
    fun count(): Int = list().size
}

/* ---------------------------------------------------------------- live status for the screen */

object Live {
    @Volatile var running = false
    @Volatile var stopping = false
    @Volatile var status = "Not listening"
    @Volatile var sub = ""
    @Volatile var score = 0.0
    @Volatile var db = -120.0
    @Volatile var top = ""
    @Volatile var barkRaw = 0.0
    @Volatile var gain = 1.0
    @Volatile var micName = ""
    @Volatile var queue = 0
    @Volatile var problem = ""
    @Volatile var todayEpisodes = 0
    @Volatile var todaySustained = 0
    @Volatile var todayMinutes = 0.0
    private val lines = ArrayDeque<String>()
    private val trend = ArrayDeque<Pair<Long, Double>>()
    const val TREND_MS = 3 * 60_000L

    /** Bark label for one frame, kept for the last 3 minutes (the trend line on the screen). */
    @Synchronized
    fun addPoint(t: Long, v: Double) {
        trend.addLast(t to v)
        while (trend.isNotEmpty() && trend.first().first < t - TREND_MS) trend.removeFirst()
    }

    @Synchronized
    fun points(): List<Pair<Long, Double>> = ArrayList(trend)
    private val fmt = SimpleDateFormat("h:mm:ss a", Locale.US)

    @Synchronized
    fun log(msg: String) {
        lines.addFirst(fmt.format(Date()) + "  " + msg)
        while (lines.size > 60) lines.removeLast()
    }

    @Synchronized
    fun logText(): String = lines.joinToString("\n")
}

/* ---------------------------------------------------------------- notifications + resume */

object Notifs {
    const val CH_LISTEN = "listening"
    const val CH_ALERT = "alerts"
    const val ID_LISTEN = 1
    const val ID_RESUME = 2

    fun channels(ctx: Context) {
        val nm = ctx.getSystemService(NotificationManager::class.java)
        nm.createNotificationChannel(NotificationChannel(CH_LISTEN, "Listening", NotificationManager.IMPORTANCE_LOW).apply {
            description = "Shown while Bark Meter is listening"
        })
        nm.createNotificationChannel(NotificationChannel(CH_ALERT, "Needs attention", NotificationManager.IMPORTANCE_HIGH).apply {
            description = "When listening stopped and needs a tap to resume"
        })
    }

    fun openApp(ctx: Context, autoStart: Boolean = false): PendingIntent {
        val i = Intent(ctx, MainActivity::class.java)
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP)
            .putExtra(MainActivity.EXTRA_AUTO_START, autoStart)
        return PendingIntent.getActivity(ctx, if (autoStart) 1 else 0, i, PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
    }

    fun listening(ctx: Context, text: String): Notification =
        Notification.Builder(ctx, CH_LISTEN)
            .setSmallIcon(R.drawable.ic_stat)
            .setContentTitle("Bark Meter is listening")
            .setContentText(text)
            .setOngoing(true)
            .setContentIntent(openApp(ctx))
            .build()
}

/**
 * Restarts listening after a reboot, an app update or Android stopping the app.
 * Android only lets the microphone start from a visible screen, so the app opens itself
 * (allowed when "Display over other apps" is on); otherwise it asks with a notification.
 */
object Resume {
    fun request(ctx: Context, why: String) {
        if (Settings.canDrawOverlays(ctx)) {
            try {
                ctx.startActivity(
                    Intent(ctx, MainActivity::class.java)
                        .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                        .putExtra(MainActivity.EXTRA_AUTO_START, true)
                )
                return
            } catch (_: Exception) {
            }
        }
        Notifs.channels(ctx)
        val n = Notification.Builder(ctx, Notifs.CH_ALERT)
            .setSmallIcon(R.drawable.ic_stat)
            .setContentTitle("Bark Meter stopped listening")
            .setContentText("Tap to resume ($why)")
            .setAutoCancel(true)
            .setContentIntent(Notifs.openApp(ctx, autoStart = true))
            .build()
        try {
            ctx.getSystemService(NotificationManager::class.java).notify(Notifs.ID_RESUME, n)
        } catch (_: SecurityException) {
        }
    }
}
