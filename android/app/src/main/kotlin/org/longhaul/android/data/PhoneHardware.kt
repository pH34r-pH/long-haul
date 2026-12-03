package org.longhaul.android.data

import android.app.ActivityManager
import android.content.Context
import android.opengl.EGL14
import android.opengl.GLES20
import android.os.Build
import android.os.Environment
import android.os.StatFs
import java.io.File
import org.json.JSONArray
import org.json.JSONObject

/** What this phone can say about itself. Unmeasured values stay out rather than being guessed. */
internal object PhoneHardware {
    fun resources(context: Context): JSONArray {
        val soc = if (Build.VERSION.SDK_INT >= 31) Build.SOC_MODEL.takeIf { it != Build.UNKNOWN } else null
        val maker = if (Build.VERSION.SDK_INT >= 31) Build.SOC_MANUFACTURER.takeIf { it != Build.UNKNOWN } else null
        val list = JSONArray().put(cpu(soc ?: Build.HARDWARE))
        runCatching { renderer() }.getOrNull()?.let { list.put(json("kind" to "gpu", "model" to it.first, "details" to lines(it.second))) }
        npuFromSpec(maker, soc)?.let { list.put(json("kind" to "npu", "model" to it, "basis" to "specification")) }
        list.put(memory(context))
        runCatching { StatFs(Environment.getDataDirectory().path).totalBytes }.getOrNull()
            ?.let { list.put(json("kind" to "storage", "model" to "Internal storage", "storageMiB" to mib(it))) }
        return list
    }

    private fun mib(bytes: Long) = bytes / (1024.0 * 1024.0)

    private fun lines(vararg values: String?): JSONArray = JSONArray().also { array -> values.filterNotNull().forEach { array.put(it) } }

    private fun cpu(model: String): JSONObject {
        val cores = Runtime.getRuntime().availableProcessors()
        val fastest = (0 until cores).mapNotNull {
            runCatching { File("/sys/devices/system/cpu/cpu$it/cpufreq/cpuinfo_max_freq").readText().trim().toLong() }.getOrNull()
        }.maxOrNull()?.takeIf { it >= 100_000 } // kHz; some virtual devices report nonsense
        val clock = fastest?.let { "Up to %.1f GHz".format(it / 1_000_000.0) }
        return json("kind" to "cpu", "model" to model,
            "details" to lines("$cores cores", clock, Build.SUPPORTED_ABIS.firstOrNull()))
    }

    private fun memory(context: Context): JSONObject {
        val info = ActivityManager.MemoryInfo()
        context.getSystemService(ActivityManager::class.java)?.getMemoryInfo(info)
        return json("kind" to "memory", "model" to "RAM", "memoryMiB" to mib(info.totalMem))
    }

    /** Asks the graphics driver for its name through a throwaway 1×1 context. Returns the name and API version. */
    private fun renderer(): Pair<String, String?>? {
        val display = EGL14.eglGetDisplay(EGL14.EGL_DEFAULT_DISPLAY)
        if (!EGL14.eglInitialize(display, IntArray(2), 0, IntArray(2), 1)) return null
        val configs = arrayOfNulls<android.opengl.EGLConfig>(1)
        val wanted = intArrayOf(EGL14.EGL_RENDERABLE_TYPE, EGL14.EGL_OPENGL_ES2_BIT, EGL14.EGL_SURFACE_TYPE, EGL14.EGL_PBUFFER_BIT, EGL14.EGL_NONE)
        if (!EGL14.eglChooseConfig(display, wanted, 0, configs, 0, 1, IntArray(1), 0)) return null
        val config = configs[0] ?: return null
        val context = EGL14.eglCreateContext(display, config, EGL14.EGL_NO_CONTEXT, intArrayOf(EGL14.EGL_CONTEXT_CLIENT_VERSION, 2, EGL14.EGL_NONE), 0)
        val surface = EGL14.eglCreatePbufferSurface(display, config, intArrayOf(EGL14.EGL_WIDTH, 1, EGL14.EGL_HEIGHT, 1, EGL14.EGL_NONE), 0)
        return try {
            if (!EGL14.eglMakeCurrent(display, surface, surface, context)) null
            else GLES20.glGetString(GLES20.GL_RENDERER)?.let { it to GLES20.glGetString(GLES20.GL_VERSION) }
        } finally {
            EGL14.eglMakeCurrent(display, EGL14.EGL_NO_SURFACE, EGL14.EGL_NO_SURFACE, EGL14.EGL_NO_CONTEXT)
            EGL14.eglDestroySurface(display, surface)
            EGL14.eglDestroyContext(display, context)
            EGL14.eglReleaseThread()
        }
    }
}

/** This phone as the Fleet tab would show it. */
internal fun thisPhone(context: Context): Vessel = Vessel(
    id = "this-phone", name = "This phone", kind = "light_craft", source = "phone", online = true, path = "local",
    resources = PhoneHardware.resources(context).objects().map(::parseResource),
)

/**
 * Android has no public way to list an NPU, so this names one only for chip families published as having it.
 * Null means unknown, not absent.
 */
internal fun npuFromSpec(maker: String?, soc: String?): String? {
    if (maker == null || soc == null) return null
    return when {
        (maker.equals("QTI", true) || maker.equals("Qualcomm", true)) && soc.startsWith("SM8") -> "Qualcomm Hexagon NPU ($soc)"
        maker.equals("Google", true) && (soc.startsWith("Tensor") || soc.startsWith("GS")) -> "Google Tensor TPU ($soc)"
        else -> null
    }
}
