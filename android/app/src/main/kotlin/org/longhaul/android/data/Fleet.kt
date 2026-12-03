package org.longhaul.android.data

import java.net.URI
import org.json.JSONArray
import org.json.JSONObject

/** A vessel as reported by the Fleet inventory service. Null means "not measured", never "zero". */
internal data class Vessel(
    val id: String, val name: String, val kind: String, val source: String,
    val online: Boolean?, val path: String?, val resources: List<VesselResource>,
    val sessions: List<SessionEvidence> = emptyList(),
)

/** An earlier session whose result the gateway verified; `source` is where it ran (browser or app). */
internal data class SessionEvidence(val source: String, val acceptedAtSeconds: Double, val tier: String)

internal data class VesselResource(val kind: String, val model: String?, val memoryMiB: Double?, val computeTops: Double?) {
    /** "8 GiB" or "4 TOPS" when the host measured one; null otherwise. */
    fun amount(): String? = memoryMiB?.let(::gib) ?: computeTops?.let { "${trim(it)} TOPS" }
}

/** The port the Fleet host listens on, in plain http. */
private const val FLEET_PORT = 8787

/** Typing https for the Fleet host's own port is an easy slip (T3's address is https), so read it as http. */
private fun plainFleetPort(uri: URI): URI {
    val slip = uri.scheme.equals("https", ignoreCase = true) && uri.port == FLEET_PORT &&
        uri.host?.lowercase()?.endsWith(".ts.net") == true
    return if (slip) URI("http" + uri.toString().substring("https".length)) else uri
}

/** Accepts an https address, plain http to a tailnet (ts.net) name since the tailnet encrypts it, or loopback when debugging. */
internal fun fleetEndpoint(value: String, allowLoopback: Boolean = false): URI {
    val uri = runCatching { plainFleetPort(URI(value.trim())) }.getOrNull()
    val host = uri?.host?.lowercase()
    val trusted = host != null && (host.endsWith(".ts.net") || (allowLoopback && host == "127.0.0.1"))
    require(uri != null && host != null && uri.userInfo == null && uri.rawQuery == null && uri.rawFragment == null &&
        (uri.rawPath.isNullOrEmpty() || uri.rawPath == "/") &&
        (uri.scheme == "https" || (uri.scheme == "http" && trusted))
    ) { "Enter the Fleet address, like http://host.your-tailnet.ts.net:8787" }
    return uri.resolve("/v1/fleet")
}

internal fun parseFleet(root: JSONObject): List<Vessel> {
    require(root.optInt("schemaVersion") == 1) { "Fleet sent a version this app doesn’t understand. Update Long Haul." }
    return root.optJSONArray("vessels").objects().map { row ->
        Vessel(
            id = row.getString("id"), name = row.optString("name", row.getString("id")), kind = row.optString("class"),
            source = row.optString("source"), online = row.boolOrNull("online"), path = row.stringOrNull("path"),
            sessions = row.optJSONArray("priorSessions").objects().map {
                SessionEvidence(it.optString("source"), it.optDouble("acceptedAt", 0.0), it.optString("tier"))
            },
            resources = row.optJSONArray("resources").objects().map {
                VesselResource(it.optString("kind"), it.stringOrNull("model"), it.doubleOrNull("memoryMiB"), it.doubleOrNull("computeTops"))
            },
        )
    }
}

private fun JSONObject.doubleOrNull(key: String): Double? = if (isNull(key)) null else optDouble(key).takeIf { !it.isNaN() }
private fun JSONObject.boolOrNull(key: String): Boolean? = if (isNull(key)) null else optBoolean(key)

internal class FleetClient(private val http: T3Http = T3Http()) {
    fun fetch(url: URI): List<Vessel> = parseFleet(http.objectRequest(url))

    fun peers(url: URI): List<TailnetPeer> = parsePeers(http.objectRequest(url.resolve("/v1/tailnet")))
}

/** One-line hardware summary: "CPU · RAM 24 GiB · 2× GPU". */
internal fun Vessel.summary(): String {
    val parts = resources.groupBy { it.kind }.mapNotNull { (kind, items) ->
        val label = when (kind) { "cpu" -> "CPU"; "gpu" -> "GPU"; "npu" -> "NPU"; "memory" -> "RAM"; else -> null } ?: return@mapNotNull null
        val amount = items.firstNotNullOfOrNull { if (kind == "memory") it.memoryMiB?.let(::gib) else it.computeTops?.let { t -> "${trim(t)} TOPS" } }
        listOfNotNull(if (items.size > 1) "${items.size}×" else null, label, amount).joinToString(" ")
    }
    return parts.joinToString(" · ").ifEmpty { "No hardware reported" }
}

private fun gib(mib: Double) = "${trim(mib / 1024)} GiB"
private fun trim(value: Double) = if (value % 1.0 == 0.0) value.toLong().toString() else "%.1f".format(value)

/** Another device on the tailnet, with the bridge's dry-run plan for adding it. */
internal data class TailnetPeer(
    val name: String, val os: String, val online: Boolean?, val inFleet: Boolean,
    val method: String, val blockers: List<String>, val steps: List<String>,
    val dnsName: String = name,
    /** The Fleet host accepts deploys from the app and this device is the kind it can deploy to. */
    val deployable: Boolean = false,
)

internal fun parsePeers(root: JSONObject): List<TailnetPeer> = root.optJSONArray("peers").objects().map { row ->
    val plan = row.optJSONObject("plan") ?: JSONObject()
    TailnetPeer(
        name = row.optString("name"), os = row.optString("os", "unknown"), online = if (row.isNull("online")) null else row.optBoolean("online"),
        inFleet = row.optBoolean("inFleet"), method = plan.optString("method"),
        blockers = plan.optJSONArray("blockers").strings(), steps = plan.optJSONArray("steps").strings(),
        dnsName = row.optString("dnsName", row.optString("name")),
        deployable = root.optBoolean("deploy") && plan.optString("method") == "ssh",
    )
}

internal fun JSONArray?.strings(): List<String> = if (this == null) emptyList() else List(length()) { optString(it) }
