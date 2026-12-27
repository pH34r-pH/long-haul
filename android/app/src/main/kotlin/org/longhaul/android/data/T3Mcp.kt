package org.longhaul.android.data

import java.io.BufferedReader
import java.io.IOException
import java.net.URI
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import org.json.JSONArray
import org.json.JSONObject

internal class T3Mcp(private val endpoint: URI, private val token: String, private val http: T3Http = T3Http()) {
    private val lock = Mutex()
    private var serial = 0
    private var protocol: String? = null
    private var session: String? = null

    suspend fun tool(name: String, arguments: JSONObject = json()): JSONObject = withContext(Dispatchers.IO) {
        lock.withLock {
            try {
                if (protocol == null) initialize()
                val result = rpc("tools/call", json("name" to name, "arguments" to arguments))
                val structured = result.optJSONObject("structuredContent")
                if (result.optBoolean("isError") || structured?.optJSONObject("error") != null) {
                    val detail = structured?.optJSONObject("error")?.optString("message")?.takeIf(String::isNotBlank)
                    throw IOException(detail ?: "T3 declined $name. Check your grant and thread permissions.")
                }
                structured ?: result.optJSONArray("content").objects().firstNotNullOfOrNull { item ->
                    if (item.optString("type") == "text") runCatching { JSONObject(item.getString("text")) }.getOrNull() else null
                } ?: throw IOException("T3 returned no data for $name.")
            } catch (failure: T3HttpError) {
                if (failure.status == 404 && session != null) {
                    protocol = null
                    session = null
                }
                throw failure
            }
        }
    }

    private fun initialize() {
        val accepted = rpc("initialize", json(
            "protocolVersion" to "2025-11-25", "capabilities" to json(),
            "clientInfo" to json("name" to "long-haul-android", "version" to "0.1.0"),
        ))
        val version = accepted.getString("protocolVersion")
        require(version in setOf("2025-11-25", "2025-06-18", "2025-03-26")) { "Unsupported MCP protocol $version." }
        protocol = version
        try {
            http.request(endpoint, json("jsonrpc" to "2.0", "method" to "notifications/initialized").toString(), headers = headers()) { _, _ -> }
        } catch (error: Exception) {
            protocol = null
            session = null
            throw error
        }
    }

    private fun headers(): Map<String, String> = buildMap {
        put("Authorization", "Bearer $token")
        put("Accept", "application/json, text/event-stream")
        protocol?.let { put("MCP-Protocol-Version", it) }
        session?.let { put("Mcp-Session-Id", it) }
    }

    private fun rpc(method: String, params: JSONObject): JSONObject {
        val id = ++serial
        val payload = json("jsonrpc" to "2.0", "id" to id, "method" to method, "params" to params)
        val response = http.request(endpoint, payload.toString(), headers = headers()) { connection, reader ->
            if (method == "initialize") session = connection.getHeaderField("Mcp-Session-Id")
            val body = reader ?: throw IOException("T3 returned an empty MCP response.")
            if (connection.contentType.orEmpty().startsWith("text/event-stream", ignoreCase = true)) body.readRpcEvent(id)
            else JSONObject(body.readBounded())
        }
        require(response.optInt("id", -1) == id) { "MCP response did not match the request." }
        response.optJSONObject("error")?.let { throw IOException(it.optString("message", "T3 MCP request failed.")) }
        return response.getJSONObject("result")
    }
}

private fun BufferedReader.readRpcEvent(id: Int): JSONObject {
    val event = StringBuilder()
    while (true) {
        val line = readLine() ?: throw IOException("T3 closed the MCP stream before responding.")
        if (line.isEmpty() && event.isNotEmpty()) {
            val message = JSONObject(event.toString())
            if (message.optInt("id", -1) == id) return message
            event.clear()
        }
        if (line.startsWith("data:")) {
            if (event.length + line.length > 4_000_000) throw IOException("T3 event exceeded the read limit.")
            event.appendLine(line.removePrefix("data:").removePrefix(" "))
        }
    }
}

internal fun JSONArray?.objects(): List<JSONObject> = if (this == null) emptyList() else
    (0 until length()).mapNotNull { optJSONObject(it) }

internal fun JSONObject.stringOrNull(key: String): String? = if (isNull(key)) null else optString(key).takeIf(String::isNotBlank)
