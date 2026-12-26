package com.barkmeter.listener

import android.annotation.SuppressLint
import android.app.NotificationManager
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.net.wifi.WifiManager
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import android.util.Base64
import com.google.mediapipe.tasks.audio.audioclassifier.AudioClassifier
import com.google.mediapipe.tasks.audio.core.RunningMode
import com.google.mediapipe.tasks.components.containers.AudioData
import com.google.mediapipe.tasks.core.BaseOptions
import org.json.JSONObject
import java.io.File
import java.io.IOException
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.TimeZone
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicReference
import kotlin.math.log10
import kotlin.math.max
import kotlin.math.sqrt

/**
 * Listens with the screen off as an Android foreground service (permanent notification),
 * using the same detector, episode and recording rules as the web Listener.
 */
class ListenerService : Service() {

    companion object {
        const val ACTION_START = "start"
        const val ACTION_STOP = "stop"

        private const val RATE = 16000
        private const val FRAME = 16384               // samples per detection frame (1.024 s), same as the web Listener
        private const val MIN_BARK_FRAMES = 3         // seconds of barking needed before an episode is logged
        private const val START_BARK_SEC = 0          // recording opens at the first bark (Dec 2026: sparse barking never reached 10 s)
        private const val KEEP_BARK_SEC = 10          // an episode's audio is kept if it is sustained or has this much barking
        private const val PATTERN_BARKS = 4           // an episode needs this many separate barks...
        private const val PATTERN_SEC = 10            // ...within this many seconds, or it is dropped (clangs, bangs)
        private const val STOP_QUIET_SEC = 30         // seconds of quiet that stop a recording
        private const val KEEP_MINUTES = 5            // keep the first and the last 5 minutes of barking
        private const val PAD_FRAMES = 2              // seconds of quiet kept after the last bark in a file
        private const val HEARTBEAT_MS = 5 * 60 * 1000L

        fun start(ctx: Context) {
            ctx.startForegroundService(Intent(ctx, ListenerService::class.java).setAction(ACTION_START))
        }

        fun stop(ctx: Context) {
            ctx.startService(Intent(ctx, ListenerService::class.java).setAction(ACTION_STOP))
        }
    }

    private lateinit var prefs: Prefs
    private lateinit var outbox: Outbox
    private val net = Executors.newSingleThreadScheduledExecutor()
    private var listenThread: Thread? = null
    @Volatile private var keepListening = false
    private var wakeLock: PowerManager.WakeLock? = null
    private var wifiLock: WifiManager.WifiLock? = null

    private val cfg = EngineConfig()
    private val newSettings = AtomicReference<JSONObject?>(null)
    @Volatile private var lastBeat = 0L
    @Volatile private var needSession = false

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        prefs = Prefs(this)
        outbox = Outbox(this)
        Notifs.channels(this)
        net.scheduleWithFixedDelay({ safeFlush() }, 5, 60, TimeUnit.SECONDS)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP -> {
                stopListening(); return START_NOT_STICKY
            }
            ACTION_START -> {
                if (!goForeground()) return START_NOT_STICKY
                startListening()
                return START_STICKY
            }
            else -> {
                // Android restarted the service after stopping the app. The microphone can only be
                // reopened from a visible screen, so reopen the app (or ask with a notification).
                if (prefs.wantRunning && prefs.linked) Resume.request(this, "Android closed the app")
                stopSelf()
                return START_NOT_STICKY
            }
        }
    }

    private fun goForeground(): Boolean {
        val n = Notifs.listening(this, "Starting…")
        return try {
            if (Build.VERSION.SDK_INT >= 29) startForeground(Notifs.ID_LISTEN, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE)
            else startForeground(Notifs.ID_LISTEN, n)
            true
        } catch (e: Exception) {
            Live.problem = "Android would not start listening in the background. Open the app and tap Start."
            Live.log("Could not start: " + e.message)
            stopSelf()
            false
        }
    }

    private fun notify(text: String) {
        try {
            getSystemService(NotificationManager::class.java).notify(Notifs.ID_LISTEN, Notifs.listening(this, text))
        } catch (_: SecurityException) {
        }
    }

    /* ================================================================ start / stop */

    @SuppressLint("WakelockTimeout")
    private fun startListening() {
        if (listenThread?.isAlive == true) return
        if (Live.stopping) {
            Live.log("Still stopping. Tap Start again in a moment."); return
        }
        prefs.wantRunning = true
        Live.problem = ""
        keepListening = true
        needSession = true
        wakeLock = (getSystemService(POWER_SERVICE) as PowerManager)
            .newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "BarkMeter:listen").apply { acquire() }
        @Suppress("DEPRECATION")
        wifiLock = (applicationContext.getSystemService(WIFI_SERVICE) as WifiManager)
            .createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF, "BarkMeter:upload").apply { setReferenceCounted(false); acquire() }
        listenThread = Thread({ listenLoop() }, "listener").apply { start() }
        // Wave to wake was removed: clear its old notification channel from phones that had it
        if (android.os.Build.VERSION.SDK_INT >= 26) (getSystemService(NOTIFICATION_SERVICE) as android.app.NotificationManager).deleteNotificationChannel("wave")
        upload()
    }

    private fun stopListening() {
        prefs.wantRunning = false
        keepListening = false
        Live.stopping = true
        val t = listenThread
        Thread {
            t?.join(5000)
            val sid = prefs.sessionId
            val tok = prefs.token
            try { net.execute {
                safeFlush()
                if (sid != null && tok != null) {
                    try { Api.rpc(tok, "stop", JSONObject().put("sessionId", sid)) } catch (_: Exception) {}
                }
                prefs.sessionId = null
            } } catch (_: java.util.concurrent.RejectedExecutionException) {}
            net.shutdown()
            try { net.awaitTermination(60, TimeUnit.SECONDS) } catch (_: InterruptedException) {}
            releaseLocks()
            Live.stopping = false
            stopForeground(STOP_FOREGROUND_REMOVE)
            stopSelf()
        }.start()
        Live.running = false
        Live.status = "Not listening"
        Live.sub = "Stopped at " + SimpleDateFormat("h:mm a", Locale.US).format(Date())
        Live.log("Monitoring stopped")
    }

    private fun releaseLocks() {
        try { wakeLock?.let { if (it.isHeld) it.release() } } catch (_: Exception) {}
        try { wifiLock?.let { if (it.isHeld) it.release() } } catch (_: Exception) {}
    }

    override fun onDestroy() {
        keepListening = false
        releaseLocks()
        if (!net.isShutdown) net.shutdownNow()
        encoder.shutdown()
        Live.running = false
        super.onDestroy()
    }

    /* ================================================================ listening loop */

    private var engine: BarkEngine? = null
    private val gate = RecGate(START_BARK_SEC, STOP_QUIET_SEC)
    private val mute = SpeechMute(FRAME)
    private var spikes = SpikeDetector(RATE)
    private var pattern = BarkPattern(PATTERN_BARKS, PATTERN_SEC * 1000L)
    private var voiceLogged = false
    private var recorder: BarkRecorder<AacWriter>? = null
    private val encoder = Executors.newSingleThreadExecutor()
    private var episodeId: String? = null
    private val clipDir by lazy { File(filesDir, "clips").apply { mkdirs() } }
    @Volatile private var dayKey = ""

    /** Frames leaving the voice check go to this episode's recorder (only while a recording is open). */
    private val toRecorder = SpeechMute.Out { p, n, _, bark, t -> recorder?.frame(t, p, n, bark) }

    @SuppressLint("MissingPermission")
    private fun listenLoop() {
        var record: AudioRecord? = null
        var classifier: AudioClassifier? = null
        try {
            Live.status = "Starting…"; Live.sub = "Loading the sound detector"
            classifier = AudioClassifier.createFromOptions(
                this,
                AudioClassifier.AudioClassifierOptions.builder()
                    .setBaseOptions(BaseOptions.builder().setModelAssetPath("yamnet.tflite").build())
                    .setRunningMode(RunningMode.AUDIO_CLIPS)
                    .setMaxResults(10)
                    .build()
            )
            val minBuf = AudioRecord.getMinBufferSize(RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT)
            // Standard microphone by default (what Chrome uses for the web Listener); the other modes
            // can be picked in the app if a phone's standard mic filters out barking.
            val (source, micName) = when (prefs.micMode) {
                1 -> MediaRecorder.AudioSource.VOICE_RECOGNITION to "voice recognition"
                2 -> MediaRecorder.AudioSource.UNPROCESSED to "unprocessed"
                else -> MediaRecorder.AudioSource.MIC to "standard"
            }
            Live.micName = micName
            record = AudioRecord(
                source, RATE, AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT, max(minBuf, FRAME * 2 * 2)
            )
            if (record.state != AudioRecord.STATE_INITIALIZED) throw IllegalStateException("Microphone not available ($micName mode). Try the Standard microphone.")
            record.startRecording()

            prefs.settings?.let { newSettings.compareAndSet(null, it) }
            applyNewSettings()
            cfg.frameSec = FRAME.toDouble() / RATE
            cfg.minBarks = max(MIN_BARK_FRAMES, cfg.minBarks)
            engine = BarkEngine(cfg, { t -> onEpisodeStart(t) }, { ep -> onEpisodeEnd(ep) })
            gate.reset()
            mute.reset()
            spikes = SpikeDetector(RATE)
            pattern = BarkPattern(PATTERN_BARKS, PATTERN_SEC * 1000L)
            voiceLogged = false

            val startedAt = System.currentTimeMillis()
            val since = "Since " + SimpleDateFormat("h:mm a", Locale.US).format(Date(startedAt))
            Live.running = true
            Live.status = "Listening"; Live.sub = since
            Live.log("Monitoring started")
            notify("Listening for barking")

            val pcm = ShortArray(FRAME)
            val floats = FloatArray(FRAME)
            var silentFrames = 0
            var wasBarking = false
            val fmt = AudioData.AudioDataFormat.builder().setNumOfChannels(1).setSampleRate(RATE.toFloat()).build()

            while (keepListening) {
                var got = 0
                while (got < FRAME && keepListening) {
                    val n = record.read(pcm, got, FRAME - got, AudioRecord.READ_BLOCKING)
                    if (n < 0) throw IOException("Microphone read error $n")
                    got += n
                }
                if (!keepListening) break
                val t = System.currentTimeMillis() - FRAME * 1000L / RATE

                applyNewSettings()
                val spikeTimes = spikes.feed(pcm, FRAME).map { t + it * 1000L / RATE }

                var sum = 0.0
                for (i in 0 until FRAME) {
                    val f = pcm[i] / 32768f
                    floats[i] = f
                    sum += f * f
                }
                val rms = sqrt(sum / FRAME)
                val db = 20 * log10(rms + 1e-9)

                // Android hands a blocked microphone over as pure silence.
                silentFrames = if (rms == 0.0) silentFrames + 1 else 0
                if (silentFrames == 60) {
                    Live.problem = "The microphone is giving only silence. Android may be blocking it: open the app, tap Stop, then Start."
                    Live.log("Microphone silent for 1 minute")
                } else if (silentFrames == 0 && Live.problem.startsWith("The microphone")) Live.problem = ""

                // Turn quiet sound up for the detector only (the recording and the dB level are unchanged).
                Live.gain = if (prefs.boost) Boost.apply(floats) else 1.0

                val cats = ArrayList<Pair<String, Double>>()
                try {
                    val audio = AudioData.create(fmt, FRAME)
                    audio.load(floats)
                    val result = classifier.classify(audio)
                    for (r in result.classificationResults()) for (c in r.classifications()) for (cat in c.categories()) {
                        cats.add(cat.categoryName() to cat.score().toDouble())
                    }
                } catch (e: Exception) {
                    Live.log("Detector error: " + e.message)
                    mute.push(pcm, FRAME, true, gate.recording, false, t, toRecorder)   // unknown sound: keep it out of the recording
                    continue
                }
                val s = BarkScore.score(cats)
                val isBark = s.bark >= cfg.threshold
                // Recordings keep barking only: any frame with a human voice (or next to one) is muted.
                val (voiceScore, voiceName) = Voice.score(cats)
                val voice = voiceScore >= Voice.THRESHOLD
                // Episode and recording gate first, so the bark that opens a recording is in it.
                val eng = engine!!
                eng.feed(t, s.bark, db)
                val hadPattern = pattern.met
                pattern.feed(spikeTimes, isBark, t + FRAME * 1000L / RATE)
                if (pattern.met && !hadPattern) Live.log("Bark pattern confirmed ($PATTERN_BARKS barks within $PATTERN_SEC s)")
                recordStep(t, isBark, (cfg.frameSec * 1000).toLong())
                val recording = gate.recording
                mute.push(pcm, FRAME, voice, recording, isBark, t, toRecorder)
                if (voice && recording && !voiceLogged) Live.log("Voice heard ($voiceName): muted in the recording")
                voiceLogged = voice && recording

                Live.score = s.bark
                Live.barkRaw = s.raw
                Live.addPoint(System.currentTimeMillis(), s.raw)
                Live.db = db
                // Top 3 sounds this frame (highest score per label), for checking what the detector hears.
                val best = HashMap<String, Double>()
                for ((n, v) in cats) if (v > (best[n] ?: -1.0)) best[n] = v
                Live.top = best.entries.sortedByDescending { it.value }.take(3)
                    .joinToString(", ") { String.format(Locale.US, "%s %.2f", it.key, it.value) }.ifEmpty { "–" } +
                    (if (s.rejected && s.raw >= cfg.threshold) "\nNot counted: ${s.otherName} louder than the bark" else "") +
                    if (voice) String.format(Locale.US, "\nVoice heard (%s %.2f): not recorded", voiceName, voiceScore) else ""
                if (eng.active) {
                    val ms = eng.runningMs(System.currentTimeMillis())
                    Live.status = "Barking detected"
                    Live.sub = "Episode running ${ms / 60000} min ${(ms / 1000) % 60} s"
                } else {
                    Live.status = "Listening"; Live.sub = since
                }
                if (eng.active != wasBarking) {
                    wasBarking = eng.active
                    notify(if (wasBarking) "Barking detected" else "Listening for barking")
                }
            }
        } catch (e: Exception) {
            Live.problem = "Listening stopped: " + (e.message ?: e.toString())
            Live.log("Listener error: " + (e.message ?: e.toString()))
            if (keepListening) {
                keepListening = false
                Resume.request(this, "error")
                prefs.wantRunning = true
                stopListeningAfterError()
            }
        } finally {
            try { mute.flush(toRecorder) } catch (_: Exception) {}
            try { engine?.finish() } catch (_: Exception) {}   // logs the open episode (and its recordings)
            try { record?.stop() } catch (_: Exception) {}
            try { record?.release() } catch (_: Exception) {}
            try { classifier?.close() } catch (_: Exception) {}
            engine = null
            Live.running = false
        }
    }

    private fun stopListeningAfterError() {
        upload()
        releaseLocks()
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    private fun applyNewSettings() {
        val s = newSettings.getAndSet(null) ?: return
        s.optDouble("threshold").takeIf { !it.isNaN() && it > 0 }?.let { cfg.threshold = it }
        s.optDouble("gapSeconds").takeIf { !it.isNaN() && it > 0 }?.let { cfg.gapSeconds = it }
        s.optDouble("sustainedMinutes").takeIf { !it.isNaN() && it > 0 }?.let { cfg.sustainedMinutes = it }
        cfg.minBarks = max(MIN_BARK_FRAMES, s.optInt("minBarks", 0))
    }

    /* ================================================================ recording */

    private fun newClip(index: Int, startMs: Long): AacWriter =
        AacWriter(File(clipDir, "seg-$index-" + System.currentTimeMillis() + ".m4a"), RATE, startMs)

    /** Runs after each frame: opens a recording stretch at a bark and closes it after 30 s of quiet. */
    private fun recordStep(t: Long, isBark: Boolean, frameMs: Long) {
        when (gate.feed(t, isBark, frameMs)) {
            RecGate.Action.START -> if (!loggedStart) { loggedStart = true; Live.log("Recording started (first bark)") }
            RecGate.Action.STOP -> {
                mute.flush(toRecorder)
                recorder?.endStretch()
            }
            null -> {}
        }
    }

    /* ================================================================ episodes */

    private var loggedStart = false

    private fun onEpisodeStart(t: Long) {
        loggedStart = false
        pattern.reset()
        val iso = SimpleDateFormat("yyyyMMddHHmmss", Locale.US).apply { timeZone = TimeZone.getTimeZone("UTC") }.format(Date(t))
        episodeId = "E" + iso + "-" + (1..4).map { "0123456789abcdefghijklmnopqrstuvwxyz".random() }.joinToString("")
        recorder = BarkRecorder(
            keepFrames = Math.round(KEEP_MINUTES * 60 * RATE / FRAME.toDouble()).toInt(),
            padFrames = PAD_FRAMES,
            newFile = { i, start -> newClip(i, start) },
            background = { job ->
                try { encoder.execute(job) } catch (_: java.util.concurrent.RejectedExecutionException) { job() }
            }
        )
        Live.log("Possible barking: waiting for $PATTERN_BARKS barks within $PATTERN_SEC s")
    }

    private fun onEpisodeEnd(ep: Episode) {
        val id = episodeId ?: return
        episodeId = null
        mute.flush(toRecorder)
        val rec = recorder
        recorder = null
        gate.reset()
        if (!ep.loggable) {
            rec?.finish { files -> files.forEach { it.file.delete() } }
            Live.log("Ignored a brief detection (under ${cfg.minBarks} s of barking)")
            return
        }
        // No bark pattern: probably clanging or another noise that only sounds like a bark. Nothing is logged or sent.
        if (!pattern.met) {
            rec?.finish { files -> files.forEach { it.file.delete() } }
            Live.log("Ignored: no bark pattern (most was ${pattern.best} within $PATTERN_SEC s, needs $PATTERN_BARKS)")
            return
        }
        val iso = SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss.SSS'Z'", Locale.US).apply { timeZone = TimeZone.getTimeZone("UTC") }
        val row = JSONObject()
            .put("id", id)
            .put("start", iso.format(Date(ep.start)))
            .put("end", iso.format(Date(ep.end)))
            .put("barkSeconds", ep.barkSeconds)
            .put("peakConf", ep.peakConf)
            .put("avgConf", ep.avgConf)
            .put("peakDb", ep.peakDb)
            .put("sustained", ep.sustained)
            .put("device", prefs.device)
            .put("sessionId", prefs.sessionId ?: "")
        outbox.add(JSONObject().put("type", "episode").put("data", row))

        // Audio is kept only for sustained episodes or ones with 10+ s of barking; brief bursts are dropped here.
        val keepAudio = ep.sustained || ep.barkSeconds >= KEEP_BARK_SEC
        // First and last 5 minutes of barking. The last file is written on the encoder thread.
        val queueClips = { all: List<AacWriter> ->
            val files = if (keepAudio) all else { all.forEach { it.file.delete() }; emptyList() }
            val hms = SimpleDateFormat("HHmmss", Locale.US)
            files.forEachIndexed { i, w ->
                val name = id + "_" + String.format(Locale.US, "%02d", i + 1) + "_" + hms.format(Date(w.startedAt)) + ".m4a"
                val f = File(clipDir, name)
                if (w.file.renameTo(f)) {
                    outbox.add(JSONObject().put("type", "clip").put("episodeId", id).put("name", name).put("file", f.path).put("mime", "audio/mp4"))
                }
            }
            Live.log(if (files.isEmpty()) "No recording kept (short burst, under $KEEP_BARK_SEC s of barking)" else "${files.size} clip(s) queued")
            Live.queue = outbox.count()
            upload()
        }
        if (rec != null) rec.finish(queueClips) else queueClips(emptyList())

        val day = SimpleDateFormat("yyyy-MM-dd", Locale.US).format(Date(ep.start))
        if (day != dayKey) {
            dayKey = day; Live.todayEpisodes = 0; Live.todaySustained = 0; Live.todayMinutes = 0.0
        }
        Live.todayEpisodes++
        if (ep.sustained) Live.todaySustained++
        Live.todayMinutes += ep.durationMin
        Live.log(String.format(Locale.US, "Episode %.1f min logged", ep.durationMin))
        Live.queue = outbox.count()
        upload()
    }

    /* ================================================================ uploads (network thread) */

    private fun safeFlush() {
        try { flush() } catch (e: Exception) { Live.log("Upload error: " + (e.message ?: e.toString())) }
    }

    private var lastNetError = ""

    private fun flush() {
        val token = prefs.token ?: return
        try {
            if (needSession && keepListening) {
                val r = Api.rpc(token, "start", JSONObject().put("device", prefs.device)) as JSONObject
                prefs.sessionId = r.optString("sessionId")
                r.optJSONObject("settings")?.let { prefs.settings = it; newSettings.set(it) }
                needSession = false
                lastBeat = System.currentTimeMillis()
                Live.log("Connected (session ${prefs.sessionId})")
            }
            for (f in outbox.list()) {
                val job = JSONObject(f.readText())
                try {
                    when (job.optString("type")) {
                        "episode" -> {
                            val d = job.getJSONObject("data")
                            if (d.optString("sessionId").isEmpty()) d.put("sessionId", prefs.sessionId ?: "")
                            Api.rpc(token, "episode", JSONObject().put("episode", d))
                        }
                        "clip" -> {
                            val cf = File(job.getString("file"))
                            if (cf.exists()) {
                                val b64 = Base64.encodeToString(cf.readBytes(), Base64.NO_WRAP)
                                Api.rpc(
                                    token, "clip", JSONObject()
                                        .put("episodeId", job.getString("episodeId"))
                                        .put("fileName", job.getString("name"))
                                        .put("data", b64)
                                        .put("mimeType", job.optString("mime", "audio/mp4"))
                                )
                                cf.delete()
                            }
                        }
                    }
                    f.delete()
                } catch (e: ServerError) {
                    if (e.message.orEmpty().startsWith("Signed out")) throw e
                    val tries = job.optInt("tries", 0) + 1
                    if (tries >= 5) {
                        Live.log("Gave up on an upload: " + e.message)
                        job.optString("file").takeIf { it.isNotEmpty() }?.let { File(it).delete() }
                        f.delete()
                    } else {
                        f.writeText(job.put("tries", tries).toString())
                    }
                }
            }
            val sid = prefs.sessionId
            if (keepListening && sid != null && System.currentTimeMillis() - lastBeat >= HEARTBEAT_MS) {
                Api.rpc(token, "heartbeat", JSONObject().put("sessionId", sid))
                (Api.rpc(token, "settings") as? JSONObject)?.let { prefs.settings = it; newSettings.set(it) }
                lastBeat = System.currentTimeMillis()
            }
            lastNetError = ""
            if (Live.problem.startsWith("Can't reach") || Live.problem.startsWith("Signed out")) Live.problem = ""
        } catch (e: ServerError) {
            Live.problem = e.message ?: "Server refused"
            Live.log("Server: " + e.message)
        } catch (e: IOException) {
            val msg = e.message ?: e.toString()
            if (msg != lastNetError) Live.log("Offline, will retry: $msg")
            lastNetError = msg
            Live.problem = "Can't reach app.barkmeter.com. Saving everything on the phone until the connection is back."
        } finally {
            Live.queue = outbox.count()
        }
    }

    /** Queues work on the network thread; ignored once the service is shutting down. */
    private fun upload() {
        try { net.execute { safeFlush() } } catch (_: java.util.concurrent.RejectedExecutionException) {}
    }
}
