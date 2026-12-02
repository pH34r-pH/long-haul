package org.longhaul.android.data

import android.app.ActivityManager
import android.content.Context
import android.os.Build
import java.net.URI
import java.util.Locale
import java.util.UUID
import org.json.JSONArray
import org.json.JSONObject

/** This install's stable vessel identity. The id is random, stored only on the phone, and never derived from hardware. */
internal class PhoneIdentity(private val context: Context) {
    private val prefs = context.getSharedPreferences("long-haul", 0)

    val id: String
        get() = prefs.getString("vessel-id", null) ?: ("phone-" + UUID.randomUUID()).also { prefs.edit().putString("vessel-id", it).apply() }

    val name: String
        get() = "${Build.MANUFACTURER.replaceFirstChar { it.titlecase(Locale.ROOT) }} ${Build.MODEL}"

    /** Only what the OS reports; unmeasured values stay null. */
    fun resources(): JSONArray {
        val memory = ActivityManager.MemoryInfo()
        context.getSystemService(ActivityManager::class.java)?.getMemoryInfo(memory)
        val soc = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) Build.SOC_MODEL.takeIf { it != Build.UNKNOWN } else null
        return JSONArray()
            .put(json("kind" to "cpu", "model" to (soc ?: Build.HARDWARE)))
            .put(json("kind" to "memory", "model" to "RAM", "memoryMiB" to memory.totalMem / (1024.0 * 1024.0)))
    }

    fun body(vararg extra: Pair<String, Any?>): JSONObject =
        json(*extra, "vessel" to json("id" to id, "name" to name, "resources" to resources()))
}

internal data class ToyJob(val token: String, val input: List<Int>)

/** Talks to the Fleet bridge's flash endpoints; the tailnet identifies this phone. */
internal class FlashClient(private val fleetUrl: URI, private val http: T3Http = T3Http()) {
    private fun post(path: String, body: JSONObject) = http.objectRequest(fleetUrl.resolve(path), body.toString())

    fun enroll(phone: PhoneIdentity) = post("/v1/flash/enroll", phone.body())

    /** Returns how many earlier sessions are now linked to this phone. */
    fun pair(phone: PhoneIdentity, code: String): Int =
        post("/v1/flash/pair", phone.body("code" to code.trim())).optJSONArray("priorSessions")?.length() ?: 0

    fun claim(): ToyJob {
        val job = post("/v1/flash/claim", JSONObject())
        val input = job.getJSONArray("input")
        return ToyJob(job.getString("token"), List(input.length()) { input.getInt(it) })
    }

    fun complete(phone: PhoneIdentity, job: ToyJob) {
        post("/v1/flash/complete", json("vesselId" to phone.id, "token" to job.token, "result" to solve(job.input)))
    }
}

/** The synthetic F0 toy workload; the gateway recomputes it, so this is only evidence if it matches. */
internal fun solve(input: List<Int>): JSONObject {
    require(input.size <= 10_000 && input.all { it in 0..999 }) { "Unexpected toy job input." }
    return json("count" to input.size, "sum" to input.sum())
}
