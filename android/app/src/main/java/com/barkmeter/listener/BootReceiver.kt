package com.barkmeter.listener

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent

/** Resumes listening after the phone restarts or the app is updated, if it was listening before. */
class BootReceiver : BroadcastReceiver() {
    override fun onReceive(ctx: Context, intent: Intent) {
        val why = when (intent.action) {
            Intent.ACTION_BOOT_COMPLETED -> "the phone restarted"
            Intent.ACTION_MY_PACKAGE_REPLACED -> "the app was updated"
            else -> return
        }
        val p = Prefs(ctx)
        if (p.linked && p.wantRunning) Resume.request(ctx, why)
    }
}
