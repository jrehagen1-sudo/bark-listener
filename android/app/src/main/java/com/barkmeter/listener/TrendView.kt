package com.barkmeter.listener

import android.content.Context
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.DashPathEffect
import android.graphics.Paint
import android.graphics.Path
import android.view.View
import kotlin.math.max

/**
 * Small live trend line: the Bark label over the last 3 minutes, newest on the right,
 * with the bark threshold as a red dashed line. The line breaks where listening stopped.
 */
class TrendView(ctx: Context) : View(ctx) {
    @Volatile var threshold = 0.25

    private val density = resources.displayMetrics.density
    private val line = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.parseColor("#378ADD"); style = Paint.Style.STROKE; strokeWidth = 1.6f * density
        strokeJoin = Paint.Join.ROUND; strokeCap = Paint.Cap.ROUND
    }
    private val dot = Paint(Paint.ANTI_ALIAS_FLAG).apply { color = Color.parseColor("#378ADD") }
    private val limit = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.parseColor("#E24B4A"); alpha = 180; style = Paint.Style.STROKE; strokeWidth = 1f * density
        pathEffect = DashPathEffect(floatArrayOf(3 * density, 3 * density), 0f)
    }
    private val path = Path()

    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        val w = width.toFloat()
        val h = height.toFloat()
        val pad = 2 * density
        val pts = Live.points()
        // Scale so the threshold sits a little below the middle and barks have room to rise.
        val top = max(threshold * 2.2, max(0.3, pts.maxOfOrNull { it.second } ?: 0.0))
        fun y(v: Double) = (h - pad - (v.coerceIn(0.0, top) / top) * (h - 2 * pad)).toFloat()
        val now = System.currentTimeMillis()
        val from = now - Live.TREND_MS
        fun x(t: Long) = ((t - from).toFloat() / Live.TREND_MS) * w

        val ty = y(threshold)
        canvas.drawLine(0f, ty, w, ty, limit)

        path.reset()
        var prevT = 0L
        var started = false
        for ((t, v) in pts) {
            if (t < from) continue
            if (!started || t - prevT > 3000) path.moveTo(x(t), y(v)) else path.lineTo(x(t), y(v))
            started = true
            prevT = t
        }
        canvas.drawPath(path, line)
        pts.lastOrNull()?.let { (t, v) -> if (now - t < 3000) canvas.drawCircle(x(t), y(v), 2 * density, dot) }
    }
}
