package com.barkmeter.listener

import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageInstaller
import android.net.Uri
import android.os.Build
import android.provider.Settings
import org.json.JSONObject
import java.io.File
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Self-update from the GitHub "android" release (the same file app.barkmeter.com/android.apk serves).
 * The release notes start with "Version 1.0.N", where N is the build's versionCode.
 * On Android 12+ the app asks to update itself without a prompt; Android shows one anyway the first
 * time (when the app was installed from the browser) or if "Install unknown apps" is off.
 */
object Updater {
    private const val RELEASE_API = "https://api.github.com/repos/jrehagen1-sudo/bark-listener/releases/tags/android"
    private const val ASSET = "BarkMeter.apk"
    private val busy = AtomicBoolean(false)

    @Volatile var status = ""

    fun currentVersion(ctx: Context): Long {
        val pi = ctx.packageManager.getPackageInfo(ctx.packageName, 0)
        @Suppress("DEPRECATION")
        return if (Build.VERSION.SDK_INT >= 28) pi.longVersionCode else pi.versionCode.toLong()
    }

    fun versionName(ctx: Context): String = ctx.packageManager.getPackageInfo(ctx.packageName, 0).versionName ?: "?"

    /**
     * Checks GitHub for a newer build and installs it. [manual] = the user tapped the button (may open
     * the "Install unknown apps" setting). Runs on its own thread; progress goes to [status] and the log.
     */
    fun checkAndInstall(ctx: Context, manual: Boolean) {
        if (!busy.compareAndSet(false, true)) return
        val app = ctx.applicationContext
        Thread({
            try {
                run(app, manual)
            } catch (e: Exception) {
                say("Update check failed: " + (e.message ?: e.toString()), manual)
            } finally {
                busy.set(false)
            }
        }, "updater").start()
    }

    private fun run(ctx: Context, manual: Boolean) {
        status = "Checking for updates…"
        val rel = JSONObject(get(RELEASE_API))
        val latest = Regex("""Version 1\.0\.(\d+)""").find(rel.optString("body"))?.groupValues?.get(1)?.toLongOrNull()
            ?: throw IllegalStateException("no version number on the release")
        val have = currentVersion(ctx)
        if (latest <= have) {
            say("App is up to date (1.0.$have)", manual); return
        }
        val assets = rel.getJSONArray("assets")
        var url: String? = null
        for (i in 0 until assets.length()) {
            val a = assets.getJSONObject(i)
            if (a.optString("name") == ASSET) url = a.optString("browser_download_url")
        }
        if (url.isNullOrEmpty()) throw IllegalStateException("the release has no $ASSET")
        if (!ctx.packageManager.canRequestPackageInstalls()) {
            say("Update 1.0.$latest is ready. Allow Bark Meter to \"Install unknown apps\" so it can update itself.", true)
            if (manual) {
                ctx.startActivity(
                    Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:" + ctx.packageName))
                        .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                )
            }
            return
        }
        status = "Downloading update 1.0.$latest…"
        Live.log("Downloading update 1.0.$latest")
        val apk = File(ctx.cacheDir, "update.apk")
        download(url, apk)
        // Installing restarts the app, so never during barking, while stopping, or while a clip is being saved.
        var waited = 0
        while (Live.stopping || Live.status == "Barking detected") {
            if (waited == 0) Live.log("Update 1.0.$latest will install when the barking episode ends")
            status = "Update 1.0.$latest waiting for barking to end…"
            Thread.sleep(10_000); waited++
        }
        if (waited > 0) Thread.sleep(15_000)
        status = "Installing update 1.0.$latest…"
        Live.log("Installing update 1.0.$latest (the app restarts by itself)")
        install(ctx, apk)
    }

    private fun install(ctx: Context, apk: File) {
        val pi = ctx.packageManager.packageInstaller
        val params = PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL).apply {
            setAppPackageName(ctx.packageName)
            if (Build.VERSION.SDK_INT >= 31) setRequireUserAction(PackageInstaller.SessionParams.USER_ACTION_NOT_REQUIRED)
        }
        val id = pi.createSession(params)
        pi.openSession(id).use { s ->
            s.openWrite("BarkMeter.apk", 0, apk.length()).use { out ->
                apk.inputStream().use { it.copyTo(out) }
                s.fsync(out)
            }
            val flags = PendingIntent.FLAG_UPDATE_CURRENT or (if (Build.VERSION.SDK_INT >= 31) PendingIntent.FLAG_MUTABLE else 0)
            val cb = PendingIntent.getBroadcast(ctx, id, Intent(ctx, UpdateReceiver::class.java), flags)
            s.commit(cb.intentSender)
        }
    }

    private fun say(msg: String, log: Boolean) {
        status = msg
        if (log) Live.log(msg)
    }

    private fun open(url: String): HttpURLConnection =
        (URL(url).openConnection() as HttpURLConnection).apply {
            connectTimeout = 15000
            readTimeout = 60000
            instanceFollowRedirects = true
            setRequestProperty("User-Agent", "BarkMeter-Android")
            setRequestProperty("Accept", "application/vnd.github+json")
        }

    private fun get(url: String): String {
        val c = open(url)
        try {
            if (c.responseCode != 200) throw IllegalStateException("GitHub answered ${c.responseCode}")
            return c.inputStream.bufferedReader().readText()
        } finally {
            c.disconnect()
        }
    }

    private fun download(url: String, to: File) {
        val c = open(url)
        c.setRequestProperty("Accept", "application/octet-stream")
        try {
            if (c.responseCode != 200) throw IllegalStateException("download answered ${c.responseCode}")
            val tmp = File(to.path + ".part")
            c.inputStream.use { inp -> tmp.outputStream().use { inp.copyTo(it) } }
            if (tmp.length() < 100_000) throw IllegalStateException("download too small")
            to.delete()
            if (!tmp.renameTo(to)) throw IllegalStateException("could not save the download")
        } finally {
            c.disconnect()
        }
    }
}

/** Result of the self-install. Android restarts the app on success (BootReceiver then resumes listening). */
class UpdateReceiver : BroadcastReceiver() {
    override fun onReceive(ctx: Context, intent: Intent) {
        when (val st = intent.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE)) {
            PackageInstaller.STATUS_PENDING_USER_ACTION -> {
                Updater.status = "Tap Update to finish installing"
                Live.log("Android asks to confirm the update")
                @Suppress("DEPRECATION")
                val confirm = intent.getParcelableExtra<Intent>(Intent.EXTRA_INTENT) ?: return
                try {
                    ctx.startActivity(confirm.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
                } catch (_: Exception) {
                    Live.log("Open Bark Meter and tap \"Check for update\" to finish")
                }
            }
            PackageInstaller.STATUS_SUCCESS -> Updater.status = "Updated"
            else -> {
                val msg = intent.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE) ?: "error $st"
                Updater.status = "Update failed: $msg"
                Live.log("Update failed: $msg")
            }
        }
    }
}
