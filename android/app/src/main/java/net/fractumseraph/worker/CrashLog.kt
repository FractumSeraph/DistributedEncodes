package net.fractumseraph.worker

import android.app.ActivityManager
import android.app.ApplicationExitInfo
import android.content.Context
import android.os.Build
import java.io.File
import java.io.PrintWriter
import java.io.StringWriter
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * Remembers why the app closed, so that the next start can show it: without
 * this a crash on a volunteer's phone leaves nothing to go on.
 *
 * An uncaught exception is written to a file (with its stack trace, which for
 * an error raised in the Python worker includes the Python traceback) before
 * Android ends the process. [recentExits] adds what Android itself recorded
 * for the last few times the process ended (Android 11+): a crash in native
 * code, "not responding", killed for memory, and so on, which no handler in
 * the app can see.
 */
object CrashLog {
    private fun file(c: Context) = File(c.filesDir, "last_crash.txt")

    private fun stamp(ms: Long) = SimpleDateFormat("yyyy-MM-dd HH:mm:ss", Locale.US).format(Date(ms))

    private fun appVersion(c: Context) = try { Updater.currentName(c) } catch (_: Throwable) { "?" }

    fun install(c: Context) {
        val app = c.applicationContext
        val previous = Thread.getDefaultUncaughtExceptionHandler()
        Thread.setDefaultUncaughtExceptionHandler { t, e ->
            try { record(app, "Thread: ${t.name}", e) } catch (_: Throwable) {}
            if (previous != null) previous.uncaughtException(t, e) else kotlin.system.exitProcess(2)
        }
    }

    fun record(c: Context, where: String, e: Throwable) {
        val sw = StringWriter()
        e.printStackTrace(PrintWriter(sw))
        val head = "${stamp(System.currentTimeMillis())}  app ${appVersion(c)}  " +
            "Android ${Build.VERSION.RELEASE} (${Build.MANUFACTURER} ${Build.MODEL})"
        file(c).writeText("$head\n$where\n${sw.toString().take(12000)}")
    }

    /** The report of the last crash, until [clear]. */
    fun pending(c: Context): String? = try {
        file(c).takeIf { it.exists() }?.readText()?.takeIf { it.isNotBlank() }
    } catch (_: Throwable) { null }

    fun clear(c: Context) {
        try { file(c).delete() } catch (_: Throwable) {}
    }

    /** What Android recorded for the last times this app's process ended. */
    fun recentExits(c: Context, max: Int = 4): List<String> {
        if (Build.VERSION.SDK_INT < 30) return emptyList()
        return try {
            val am = c.getSystemService(Context.ACTIVITY_SERVICE) as ActivityManager
            am.getHistoricalProcessExitReasons(c.packageName, 0, max).map {
                val desc = it.description?.takeIf { d -> d.isNotBlank() }?.let { d -> ": $d" } ?: ""
                "${stamp(it.timestamp)}  ${reasonName(it.reason)} (status ${it.status})$desc"
            }
        } catch (_: Throwable) { emptyList() }
    }

    private fun reasonName(r: Int) = when (r) {
        ApplicationExitInfo.REASON_EXIT_SELF -> "the app ended itself"
        ApplicationExitInfo.REASON_SIGNALED -> "killed by a signal"
        ApplicationExitInfo.REASON_LOW_MEMORY -> "killed: the device was out of memory"
        ApplicationExitInfo.REASON_CRASH -> "crash (app code)"
        ApplicationExitInfo.REASON_CRASH_NATIVE -> "crash (native code)"
        ApplicationExitInfo.REASON_ANR -> "not responding"
        ApplicationExitInfo.REASON_INITIALIZATION_FAILURE -> "could not start"
        ApplicationExitInfo.REASON_PERMISSION_CHANGE -> "a permission changed"
        ApplicationExitInfo.REASON_EXCESSIVE_RESOURCE_USAGE -> "killed: used too many resources"
        ApplicationExitInfo.REASON_USER_REQUESTED -> "closed by the user or the system"
        ApplicationExitInfo.REASON_USER_STOPPED -> "stopped by the user"
        ApplicationExitInfo.REASON_DEPENDENCY_DIED -> "something it depends on ended"
        ApplicationExitInfo.REASON_OTHER -> "ended by the system"
        else -> "reason $r"
    }
}
