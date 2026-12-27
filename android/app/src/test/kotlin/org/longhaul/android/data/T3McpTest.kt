package org.longhaul.android.data

import com.sun.net.httpserver.HttpExchange
import com.sun.net.httpserver.HttpServer
import java.net.InetSocketAddress
import kotlinx.coroutines.runBlocking
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Test

class T3McpTest {
    @Test
    fun endpointRequiresHttpsOutsideDebugLoopback() {
        assertEquals("example.ts.net", t3Endpoint("https://example.ts.net/mcp").host)
        assertThrows(IllegalArgumentException::class.java) { t3Endpoint("http://127.0.0.1/mcp") }
        assertThrows(IllegalArgumentException::class.java) { t3Endpoint("https://user@example.ts.net/mcp") }
        assertThrows(IllegalArgumentException::class.java) { t3Endpoint("https://example.ts.net/mcp?token=abc") }
    }

    @Test
    fun negotiatesSessionAndReadsTheMatchingSseResponse() = runBlocking {
        val requests = mutableListOf<Pair<JSONObject, Map<String, String>>>()
        val server = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        server.createContext("/mcp") { request ->
            val input = JSONObject(request.requestBody.bufferedReader().use { it.readText() })
            val headers = request.requestHeaders.entries.associate { it.key.lowercase() to it.value.first() }
            val method = input.getString("method")
            synchronized(requests) { requests.add(input to headers) }
            when (method) {
                "initialize" -> {
                    request.responseHeaders.add("Mcp-Session-Id", "session-1")
                    request.answer(json("id" to input.getInt("id"), "result" to json("protocolVersion" to "2025-11-25")).toString())
                }
                "notifications/initialized" -> {
                    request.sendResponseHeaders(202, -1)
                    request.close()
                }
                else -> {
                    val response = json("id" to input.getInt("id"), "result" to json("structuredContent" to json("threadId" to "thread-1")))
                    request.answer("data: {\"method\":\"notifications/message\"}\n\ndata: $response\n\n", "text/event-stream")
                }
            }
        }
        server.start()
        try {
            val endpoint = t3Endpoint("http://127.0.0.1:${server.address.port}/mcp", allowLoopback = true)
            val thread = T3Chat(T3Mcp(endpoint, "fixture-token")).launch(
                Project("p1", "Project"), Selection("provider", "m1", mapOf("effort" to "high")), "A title", "A prompt", "request-1",
            )
            assertEquals("thread-1", thread.id)
            val snapshot = synchronized(requests) { requests.toList() }
            assertEquals(listOf("initialize", "notifications/initialized", "tools/call"), snapshot.map { it.first.getString("method") })
            val (call, headers) = snapshot.last()
            assertEquals("Bearer fixture-token", headers["authorization"])
            assertEquals("session-1", headers["mcp-session-id"])
            assertEquals("2025-11-25", headers["mcp-protocol-version"])
            val params = call.getJSONObject("params")
            assertEquals("t3_thread_launch", params.getString("name"))
            val args = params.getJSONObject("arguments")
            assertEquals("request-1", args.getString("clientRequestId"))
            assertEquals("full-access", args.getString("runtimeMode"))
            assertEquals("A title", args.getString("title"))
            val run = args.getJSONObject("modelSelection")
            assertEquals("provider", run.getString("instanceId"))
            assertEquals("high", run.getJSONArray("options").getJSONObject(0).getString("value"))
        } finally {
            server.stop(0)
        }
    }

    private fun HttpExchange.answer(body: String, type: String = "application/json") {
        val bytes = body.toByteArray()
        responseHeaders.add("Content-Type", type)
        sendResponseHeaders(200, bytes.size.toLong())
        responseBody.use { it.write(bytes) }
    }
}
