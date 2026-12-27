package org.longhaul.android.data

import java.net.URI
import java.net.URLEncoder
import org.json.JSONObject

/** The Fleet host's live plan for one device, made after it checked its own SSH access. */
internal data class DeployPlan(
    val hash: String, val steps: List<String>, val blockers: List<String>, val update: Boolean, val canUndo: Boolean,
) {
    val canRun: Boolean get() = blockers.isEmpty()
}

internal data class DeployStep(val name: String, val ok: Boolean, val detail: String)

internal data class DeployRun(val state: String, val kind: String, val steps: List<DeployStep>) {
    val running: Boolean get() = state == "running"
}

internal fun parsePlan(root: JSONObject) = DeployPlan(
    hash = root.getString("hash"),
    steps = root.optJSONArray("steps").strings(), blockers = root.optJSONArray("blockers").strings(),
    update = root.optBoolean("update"), canUndo = root.optBoolean("canUndo"),
)

internal fun parseRun(root: JSONObject) = DeployRun(
    state = root.getString("state"), kind = root.optString("kind", "deploy"),
    steps = root.optJSONArray("steps").objects().map { DeployStep(it.optString("name"), it.optBoolean("ok"), it.optString("detail")) },
)

/** Asks the Fleet host to deploy. The phone holds no SSH access; it only names a device and quotes the plan it showed. */
internal class DeployClient(private val fleet: URI, private val http: T3Http = T3Http()) {
    fun plan(peer: String): DeployPlan = parsePlan(call("/v1/deploy/plan?peer=${encode(peer)}"))

    fun start(peer: String, planHash: String, kind: String): String =
        call("/v1/deploy", json("peer" to peer, "plan" to planHash, "kind" to kind).toString()).getString("id")

    fun run(id: String): DeployRun = parseRun(call("/v1/deploy/run?id=${encode(id)}"))

    // The custom header is what the bridge requires; a web page cannot send it across origins.
    private fun call(path: String, body: String? = null): JSONObject =
        http.request(fleet.resolve(path), body, headers = mapOf("X-Long-Haul-Deploy" to "1")) { _, reader ->
            JSONObject(requireNotNull(reader).readBounded())
        }

    private fun encode(value: String) = URLEncoder.encode(value, "UTF-8")
}
