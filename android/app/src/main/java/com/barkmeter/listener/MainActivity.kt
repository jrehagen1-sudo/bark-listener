package com.barkmeter.listener

import android.Manifest
import android.app.Activity
import android.app.AlertDialog
import android.app.NotificationManager
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.provider.Settings
import android.text.InputFilter
import android.text.InputType
import android.view.Gravity
import android.view.View
import android.view.WindowInsets
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import org.json.JSONObject
import java.util.Locale

class MainActivity : Activity() {

    companion object {
        const val EXTRA_AUTO_START = "autoStart"
        private const val REQ_START = 1
        private const val REQ_NOTIFY = 2
    }

    private lateinit var prefs: Prefs
    private val ui = Handler(Looper.getMainLooper())

    private lateinit var linkBox: LinearLayout
    private lateinit var mainBox: LinearLayout
    private lateinit var codeIn: EditText
    private lateinit var linkMsg: TextView
    private lateinit var account: TextView
    private lateinit var statusTxt: TextView
    private lateinit var trendView: TrendView
    private lateinit var subTxt: TextView
    private lateinit var problemTxt: TextView
    private lateinit var meterTxt: TextView
    private lateinit var todayTxt: TextView
    private lateinit var startBtn: Button
    private lateinit var deviceIn: EditText
    private lateinit var logTxt: TextView
    private lateinit var updateTxt: TextView
    private val checks = mutableListOf<Pair<Button, () -> Boolean>>()

    private val tick = object : Runnable {
        override fun run() {
            refresh(); ui.postDelayed(this, 1000)
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        prefs = Prefs(this)
        Notifs.channels(this)
        setContentView(build())
        handleAutoStart(intent)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        handleAutoStart(intent)
    }

    /** Opened by a wave over the sensor: turn the screen on and show over the lock screen, this time only. */
    override fun onStart() {
        if (WaveWaker.pending) {
            WaveWaker.pending = false
            showForWave(true)
        }
        super.onStart()
    }

    override fun onStop() {
        showForWave(false)
        super.onStop()
    }

    @Suppress("DEPRECATION")
    private fun showForWave(on: Boolean) {
        if (Build.VERSION.SDK_INT >= 27) {
            setShowWhenLocked(on); setTurnScreenOn(on)
        } else {
            val f = android.view.WindowManager.LayoutParams.FLAG_SHOW_WHEN_LOCKED or android.view.WindowManager.LayoutParams.FLAG_TURN_SCREEN_ON
            if (on) window.addFlags(f) else window.clearFlags(f)
        }
    }

    override fun onResume() {
        super.onResume()
        render()
        ui.post(tick)
    }

    override fun onPause() {
        ui.removeCallbacks(tick)
        super.onPause()
    }

    /** Opened by the app itself after a restart: start listening while the screen is showing, then step aside. */
    private fun handleAutoStart(i: Intent?) {
        if (i?.getBooleanExtra(EXTRA_AUTO_START, false) != true) return
        i.removeExtra(EXTRA_AUTO_START)
        getSystemService(NotificationManager::class.java).cancel(Notifs.ID_RESUME)
        if (prefs.linked && prefs.wantRunning && hasMic() && !Live.running) {
            ListenerService.start(this)
            Live.log("Resumed listening by itself")
            ui.postDelayed({ moveTaskToBack(true) }, 3000)
        }
    }

    /* ================================================================ actions */

    private fun isOn() = Live.running || Live.status.startsWith("Starting")

    private fun hasMic() = checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED

    private fun onStartStop() {
        if (isOn()) {
            ListenerService.stop(this)
            // Look for a new version once stopping has finished (uploads and the last clip saved).
            ui.postDelayed({ Updater.checkAndInstall(this, manual = false) }, 15_000)
            return
        }
        // Start right away; if a new version exists it installs and listening resumes by itself.
        Updater.checkAndInstall(this, manual = false)
        val need = mutableListOf<String>()
        if (!hasMic()) need += Manifest.permission.RECORD_AUDIO
        if (Build.VERSION.SDK_INT >= 33 && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            need += Manifest.permission.POST_NOTIFICATIONS
        }
        if (need.isNotEmpty()) requestPermissions(need.toTypedArray(), REQ_START)
        else ListenerService.start(this)
    }

    override fun onRequestPermissionsResult(requestCode: Int, permissions: Array<out String>, grantResults: IntArray) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode == REQ_START) {
            if (hasMic()) ListenerService.start(this)
            else Live.problem = "Bark Meter needs the microphone. Allow it under Settings → Apps → Bark Meter → Permissions."
        }
        render()
    }

    private fun link() {
        val code = codeIn.text.toString().trim()
        if (code.isEmpty()) {
            linkMsg.text = "Enter the code from the website."; return
        }
        linkMsg.text = "Linking…"
        Thread {
            val msg = try {
                val r = Api.post("/api/device/claim", JSONObject().put("code", code).put("device", prefs.device), null) as JSONObject
                prefs.token = r.getString("token")
                prefs.email = r.optString("email")
                prefs.name = r.optString("name")
                ""
            } catch (e: ServerError) {
                e.message ?: "That code didn't work."
            } catch (e: Exception) {
                "Can't reach app.barkmeter.com. Check the Wi-Fi and try again."
            }
            runOnUiThread {
                linkMsg.text = msg
                if (msg.isEmpty()) {
                    codeIn.setText(""); Live.log("Linked to " + prefs.email)
                }
                render()
            }
        }.start()
    }

    private fun unlink() {
        AlertDialog.Builder(this)
            .setTitle("Unlink this phone?")
            .setMessage("Listening stops and this phone signs out of " + prefs.email + ". Anything not uploaded yet stays on the phone.")
            .setPositiveButton("Unlink") { _, _ ->
                if (Live.running) ListenerService.stop(this)
                prefs.unlink()
                render()
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    /* ================================================================ screen */

    private fun render() {
        val linked = prefs.linked
        linkBox.visibility = if (linked) View.GONE else View.VISIBLE
        mainBox.visibility = if (linked) View.VISIBLE else View.GONE
        if (linked) account.text = "Signed in as " + (prefs.name.ifEmpty { prefs.email }) + "\n" + prefs.email
        refresh()
    }

    private fun refresh() {
        if (!prefs.linked) return
        statusTxt.text = Live.status
        statusTxt.setTextColor(
            when {
                Live.status == "Barking detected" -> Color.parseColor("#B42318")
                Live.running -> Color.parseColor("#1A7F37")
                else -> Color.parseColor("#1F2A37")
            }
        )
        subTxt.text = Live.sub
        trendView.threshold = prefs.settings?.optDouble("threshold", 0.25)?.takeIf { !it.isNaN() } ?: 0.25
        trendView.invalidate()
        problemTxt.text = Live.problem
        problemTxt.visibility = if (Live.problem.isEmpty()) View.GONE else View.VISIBLE
        meterTxt.text = if (Live.running) String.format(
            Locale.US, "Bark score %.2f (needs %.2f) · Bark label %.2f\nLevel %.0f dBFS · %s microphone · boost %s\nTop sounds: %s",
            Live.score, prefs.settings?.optDouble("threshold", 0.25) ?: 0.25, Live.barkRaw, Live.db, Live.micName,
            if (Live.gain > 1.05) String.format(Locale.US, "%.1f×", Live.gain) else "off", Live.top
        ) else ""
        meterTxt.visibility = if (Live.running) View.VISIBLE else View.GONE
        todayTxt.text = String.format(
            Locale.US, "Today: %d episodes · %d sustained · %.0f min%s", Live.todayEpisodes, Live.todaySustained, Live.todayMinutes,
            if (Live.queue > 0) "\nWaiting to upload: ${Live.queue}" else ""
        )
        val on = isOn()
        startBtn.text = when {
            Live.stopping -> "Stopping…"
            on -> "Stop listening"
            else -> "Start listening"
        }
        startBtn.isEnabled = !Live.stopping
        tint(startBtn, if (on) "#6B7480" else "#B42318")
        for ((b, ok) in checks) {
            val done = ok()
            b.text = if (done) "✓ Done" else "Set up"
            b.isEnabled = !done
        }
        logTxt.text = Live.logText()
        updateTxt.text = "Version " + Updater.versionName(this) + (if (Updater.status.isNotEmpty()) " · " + Updater.status else "")
    }

    private fun build(): View {
        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(18), dp(18), dp(18), dp(24))
        }
        val scroll = ScrollView(this).apply {
            setBackgroundColor(Color.parseColor("#F5F6F8"))
            addView(root)
        }
        // Keep content clear of the status and navigation bars (Android 15 draws edge to edge).
        scroll.setOnApplyWindowInsetsListener { v, insets ->
            if (Build.VERSION.SDK_INT >= 30) {
                val b = insets.getInsets(WindowInsets.Type.systemBars())
                v.setPadding(b.left, b.top, b.right, b.bottom)
            } else {
                @Suppress("DEPRECATION")
                v.setPadding(insets.systemWindowInsetLeft, insets.systemWindowInsetTop, insets.systemWindowInsetRight, insets.systemWindowInsetBottom)
            }
            insets
        }

        root.addView(text("Bark Meter", 26f, bold = true))
        root.addView(text("Listener for the phone by the window", 14f, color = "#6B7480"), lp(bottom = 12))

        /* ---------- link */
        linkBox = vbox()
        val linkCard = card()
        linkCard.addView(text("Link this phone to your account", 17f, bold = true))
        linkCard.addView(text("1. On your computer or another phone, sign in at app.barkmeter.com\n2. Tap \"Get link code\"\n3. Type the code here", 14f, color = "#4B5563"), lp(top = 6, bottom = 10))
        codeIn = EditText(this).apply {
            hint = "ABCD-EFGH"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_CAP_CHARACTERS or InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS
            filters = arrayOf(InputFilter.AllCaps(), InputFilter.LengthFilter(12))
            textSize = 22f
            typeface = Typeface.MONOSPACE
        }
        linkCard.addView(codeIn)
        linkCard.addView(button("Link", "#B42318") { link() }, lp(top = 8))
        linkMsg = text("", 14f, color = "#B54708")
        linkCard.addView(linkMsg, lp(top = 6))
        linkBox.addView(linkCard)
        root.addView(linkBox)

        /* ---------- main */
        mainBox = vbox()
        val statusCard = card()
        statusTxt = text("Not listening", 24f, bold = true)
        subTxt = text("", 14f, color = "#6B7480")
        problemTxt = text("", 14f, color = "#B54708")
        meterTxt = text("", 13f, color = "#4B5563")
        todayTxt = text("", 14f, color = "#1F2A37")
        // Title with the live 3-minute Bark label trend line filling the space after it.
        val head = hbox()
        head.addView(statusTxt, LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT))
        val trendCol = vbox()
        trendView = TrendView(this)
        trendCol.addView(trendView, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, dp(30)))
        val labels = hbox()
        labels.addView(text("3 min ago", 11f, color = "#6B7480"), LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        labels.addView(text("now", 11f, color = "#6B7480"))
        trendCol.addView(labels)
        head.addView(trendCol, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f).apply { leftMargin = dp(10) })
        statusCard.addView(head)
        statusCard.addView(subTxt)
        statusCard.addView(problemTxt, lp(top = 6))
        statusCard.addView(meterTxt, lp(top = 8))
        statusCard.addView(todayTxt, lp(top = 8))
        startBtn = button("Start listening", "#B42318") { onStartStop() }
        startBtn.textSize = 18f
        statusCard.addView(startBtn, lp(top = 12))
        mainBox.addView(statusCard)

        val setup = card()
        setup.addView(text("Keep it running", 17f, bold = true))
        setup.addView(text("Do these once so Android never stops the listener.", 14f, color = "#6B7480"), lp(bottom = 6))
        setup.addView(check("Microphone", "Needed to hear barking.", { hasMic() }) {
            requestPermissions(arrayOf(Manifest.permission.RECORD_AUDIO), REQ_START)
        })
        if (Build.VERSION.SDK_INT >= 33) setup.addView(check("Notifications", "Shows that it's listening, and alerts if it stops.", {
            checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED
        }) { requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), REQ_NOTIFY) })
        setup.addView(check("Battery: Unrestricted", "Stops Android from pausing the app to save battery.", {
            (getSystemService(POWER_SERVICE) as PowerManager).isIgnoringBatteryOptimizations(packageName)
        }) {
            try {
                @Suppress("BatteryLife")
                startActivity(Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, Uri.parse("package:$packageName")))
            } catch (_: Exception) {
                startActivity(Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS))
            }
        })
        setup.addView(check("Restart by itself", "Turn on \"Display over other apps\" so listening resumes after a reboot or update.", {
            Settings.canDrawOverlays(this)
        }) {
            startActivity(Intent(Settings.ACTION_MANAGE_OVERLAY_PERMISSION, Uri.parse("package:$packageName")))
        })
        setup.addView(micPicker())
        setup.addView(text("Samsung phones: also go to Settings → Battery → Background usage limits → Never sleeping apps, and add Bark Meter. Keep the phone plugged in.", 13f, color = "#6B7480"), lp(top = 8))
        mainBox.addView(setup)

        val devCard = card()
        devCard.addView(text("This phone", 17f, bold = true))
        account = text("", 14f, color = "#4B5563")
        devCard.addView(account, lp(top = 4, bottom = 8))
        devCard.addView(text("Device name (shows in your log)", 13f, color = "#6B7480"))
        deviceIn = EditText(this).apply { setText(prefs.device); textSize = 16f; isSingleLine = true }
        devCard.addView(deviceIn)
        val row = hbox()
        row.addView(button("Save name", "#1F2A37") {
            prefs.device = deviceIn.text.toString().trim().ifEmpty { "Android " + Build.MODEL }
            deviceIn.setText(prefs.device)
            Live.log("Device name saved (used from the next Start)")
        }, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f).apply { rightMargin = dp(8) })
        row.addView(button("Dashboard", "#1F2A37") {
            startActivity(Intent(Intent.ACTION_VIEW, Uri.parse("$BASE_URL/dashboard")))
        }, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        devCard.addView(row, lp(top = 8))
        updateTxt = text("", 13f, color = "#6B7480")
        devCard.addView(updateTxt, lp(top = 10))
        devCard.addView(button("Check for update", "#1F2A37") { Updater.checkAndInstall(this, manual = true) }, lp(top = 6))
        devCard.addView(button("Unlink this phone", "#9AA1AA") { unlink() }, lp(top = 8))
        mainBox.addView(devCard)

        val logCard = card()
        logCard.addView(text("Activity", 17f, bold = true))
        logTxt = text("", 12f, color = "#374151").apply { typeface = Typeface.MONOSPACE }
        logCard.addView(logTxt, lp(top = 6))
        mainBox.addView(logCard)
        root.addView(mainBox)

        return scroll
    }

    /** Lets the owner try another microphone mode if barks score low (takes effect on the next Start). */
    private fun micPicker(): View {
        val names = arrayOf("Standard (recommended)", "Voice recognition", "Unprocessed")
        val col = vbox().apply { setPadding(0, dp(8), 0, dp(8)) }
        col.addView(text("Microphone mode", 15f, bold = true))
        col.addView(text("If barks score low, try another mode, then tap Stop and Start.", 13f, color = "#6B7480"))
        val b = button(names[prefs.micMode.coerceIn(0, 2)], "#1F2A37") {}
        b.textSize = 14f
        b.setOnClickListener {
            AlertDialog.Builder(this).setTitle("Microphone mode")
                .setSingleChoiceItems(names, prefs.micMode.coerceIn(0, 2)) { d, which ->
                    prefs.micMode = which
                    b.text = names[which]
                    Live.log("Microphone mode: " + names[which] + (if (Live.running) " (tap Stop, then Start)" else ""))
                    d.dismiss()
                }.show()
        }
        col.addView(b, lp(top = 6))
        col.addView(text("Volume boost", 15f, bold = true), lp(top = 12))
        col.addView(text("Turns quiet sound up (up to 20×) before the detector listens. Recordings are not changed.", 13f, color = "#6B7480"))
        val bb = button(if (prefs.boost) "On (automatic)" else "Off", "#1F2A37") {}
        bb.textSize = 14f
        bb.setOnClickListener {
            prefs.boost = !prefs.boost
            bb.text = if (prefs.boost) "On (automatic)" else "Off"
            Live.log("Volume boost " + if (prefs.boost) "on" else "off")
        }
        col.addView(bb, lp(top = 6))
        return col
    }

    /* ---------- small view helpers */

    private fun dp(v: Int) = (v * resources.displayMetrics.density).toInt()

    private fun lp(top: Int = 0, bottom: Int = 0) = LinearLayout.LayoutParams(
        LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT
    ).apply { topMargin = dp(top); bottomMargin = dp(bottom) }

    private fun vbox() = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
    private fun hbox() = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL }

    private fun card(): LinearLayout = vbox().apply {
        setPadding(dp(16), dp(14), dp(16), dp(16))
        background = GradientDrawable().apply {
            setColor(Color.WHITE); cornerRadius = dp(12).toFloat(); setStroke(dp(1), Color.parseColor("#E2E5EA"))
        }
        layoutParams = lp(bottom = 12)
    }

    private fun text(s: String, size: Float, bold: Boolean = false, color: String = "#1F2A37") = TextView(this).apply {
        text = s
        textSize = size
        setTextColor(Color.parseColor(color))
        if (bold) setTypeface(typeface, Typeface.BOLD)
    }

    private fun tint(b: Button, color: String) {
        b.background = GradientDrawable().apply { setColor(Color.parseColor(color)); cornerRadius = dp(10).toFloat() }
    }

    private fun button(label: String, color: String, onClick: () -> Unit) = Button(this).apply {
        text = label
        isAllCaps = false
        setTextColor(Color.WHITE)
        textSize = 16f
        tint(this, color)
        setOnClickListener { onClick() }
    }

    private fun check(title: String, help: String, ok: () -> Boolean, fix: () -> Unit): View {
        val row = hbox().apply { setPadding(0, dp(8), 0, dp(8)) }
        val col = vbox()
        col.addView(text(title, 15f, bold = true))
        col.addView(text(help, 13f, color = "#6B7480"))
        row.addView(col, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        val b = button("Set up", "#1F2A37") { fix() }
        b.textSize = 14f
        row.addView(b, LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT).apply { leftMargin = dp(10) })
        checks += b to ok
        return row
    }
}
