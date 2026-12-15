package com.barkmeter.listener

import android.media.MediaCodec
import android.media.MediaCodecInfo
import android.media.MediaFormat
import android.media.MediaMuxer
import java.io.File
import java.nio.ByteOrder

/**
 * Encodes 16-bit mono PCM to an AAC .m4a file (32 kbps, about 1.2 MB per 5 minutes).
 * Android has no built-in MP3 encoder; AAC plays on iPhone, Windows, Chrome and in email.
 */
class AacWriter(val file: File, private val sampleRate: Int, val startedAt: Long = System.currentTimeMillis()) : ClipOut {
    private val codec: MediaCodec = MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_AUDIO_AAC)
    private val muxer = MediaMuxer(file.path, MediaMuxer.OutputFormat.MUXER_OUTPUT_MPEG_4)
    private val info = MediaCodec.BufferInfo()
    private var track = -1
    private var muxing = false
    private var samples = 0L

    init {
        val fmt = MediaFormat.createAudioFormat(MediaFormat.MIMETYPE_AUDIO_AAC, sampleRate, 1).apply {
            setInteger(MediaFormat.KEY_AAC_PROFILE, MediaCodecInfo.CodecProfileLevel.AACObjectLC)
            setInteger(MediaFormat.KEY_BIT_RATE, 32000)
            setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, 32768)
        }
        codec.configure(fmt, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE)
        codec.start()
    }

    override fun write(pcm: ShortArray, count: Int) {
        var off = 0
        var spins = 0
        while (off < count) {
            val idx = codec.dequeueInputBuffer(10_000)
            if (idx >= 0) {
                val buf = codec.getInputBuffer(idx)!!
                buf.clear()
                buf.order(ByteOrder.nativeOrder())
                val n = minOf(count - off, buf.remaining() / 2)
                buf.asShortBuffer().put(pcm, off, n)
                codec.queueInputBuffer(idx, 0, n * 2, samples * 1_000_000L / sampleRate, 0)
                off += n
                samples += n
            } else if (++spins > 500) {
                break // encoder stuck; drop the rest of this frame rather than freezing the listener
            }
            drain(false)
        }
    }

    /** Finishes the file. Returns false (and deletes the file) if nothing was written. */
    override fun close(): Boolean {
        try {
            val idx = codec.dequeueInputBuffer(100_000)
            if (idx >= 0) {
                codec.queueInputBuffer(idx, 0, 0, samples * 1_000_000L / sampleRate, MediaCodec.BUFFER_FLAG_END_OF_STREAM)
                drain(true)
            }
        } catch (_: Exception) {
        }
        try { codec.stop() } catch (_: Exception) {}
        codec.release()
        val ok = muxing
        try { if (muxing) muxer.stop() } catch (_: Exception) {}
        try { muxer.release() } catch (_: Exception) {}
        if (!ok || file.length() == 0L) {
            file.delete(); return false
        }
        return true
    }

    private fun drain(untilEnd: Boolean) {
        var waits = 0
        while (true) {
            val o = codec.dequeueOutputBuffer(info, if (untilEnd) 10_000 else 0)
            when {
                o == MediaCodec.INFO_TRY_AGAIN_LATER -> {
                    if (!untilEnd || ++waits > 200) return
                }
                o == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED -> {
                    if (!muxing) {
                        track = muxer.addTrack(codec.outputFormat)
                        muxer.start()
                        muxing = true
                    }
                }
                o >= 0 -> {
                    val out = codec.getOutputBuffer(o)!!
                    if (info.flags and MediaCodec.BUFFER_FLAG_CODEC_CONFIG != 0) info.size = 0
                    if (info.size > 0 && muxing) {
                        out.position(info.offset)
                        out.limit(info.offset + info.size)
                        muxer.writeSampleData(track, out, info)
                    }
                    codec.releaseOutputBuffer(o, false)
                    if (info.flags and MediaCodec.BUFFER_FLAG_END_OF_STREAM != 0) return
                }
            }
        }
    }
}
