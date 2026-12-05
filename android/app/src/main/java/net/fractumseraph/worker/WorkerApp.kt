package net.fractumseraph.worker

import android.app.Application
import com.chaquo.python.PyObject
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform

/** Starts the embedded Python once per process; [py] is the worker driver
 *  (app/src/main/python/android_worker.py). */
class WorkerApp : Application() {
    override fun onCreate() {
        super.onCreate()
        CrashLog.install(this)
        try {
            if (!Python.isStarted()) Python.start(AndroidPlatform(this))
        } catch (e: Throwable) {
            // Do not die here: the screen shows the report instead, and the
            // updater can still install a fixed version.
            try { CrashLog.record(this, "Python could not start", e) } catch (_: Throwable) {}
            pythonFailed = true
        }
    }

    companion object {
        /** Python did not start: nothing may call [py]. */
        @Volatile var pythonFailed = false
        val py: PyObject by lazy { Python.getInstance().getModule("android_worker") }
    }
}
