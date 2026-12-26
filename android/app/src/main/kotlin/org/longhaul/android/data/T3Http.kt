package org.longhaul.android.data

import java.io.BufferedReader
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URI
import java.nio.charset.StandardCharsets.UTF_8
import org.json.JSONObject

internal class T3HttpError(val status: Int) : IOException("T3 returned HTTP $status.")

internal fun json(vararg values: Pair<String, Any?>): JSONObject = JSONObject().apply {
    for ((key, value) in values) if (value != null) put(key, value)
}

internal fun t3Endpoint(value: String, allowLoopback: Boolean = false): URI {
    val uri = runCatching { URI(value.trim()) }.getOrNull()
    val loopback = allowLoopback && uri?.scheme == "http" && uri.host == "127.0.0.1"
    require(uri != null && (uri.scheme == "https" || loopback) && uri.host != null &&
        uri.userInfo == null && uri.rawFragment == null && uri.rawQuery == null && uri.rawPath == "/mcp"
    ) { "Enter the HTTPS MCP URL from T3 Code, ending in /mcp." }
    return uri
}

internal typealias HttpHeaders = Map<String, String>
internal typealias ConnectionHook = (HttpURLConnection) -> Unit
internal typealias ResponseReader<T> = (HttpURLConnection, BufferedReader?) -> T

internal class T3Http {
    fun <T> request(
        url: URI,
        body: String? = null,
        contentType: String = "application/json",
        headers: HttpHeaders = emptyMap(),
        opened: ConnectionHook = {},
        read: ResponseReader<T>,
    ): T {
        val connection = url.toURL().openConnection() as HttpURLConnection
        try {
            connection.instanceFollowRedirects = false
            connection.connectTimeout = 12_000
            connection.readTimeout = 20_000
            connection.useCaches = false
            opened(connection)
            for ((key, value) in headers) connection.setRequestProperty(key, value)
            if (body != null) {
                connection.requestMethod = "POST"
                connection.doOutput = true
                connection.setRequestProperty("Content-Type", contentType)
                connection.outputStream.use { it.write(body.toByteArray(UTF_8)) }
            }
            val code = connection.responseCode
            if (code !in 200..299) throw T3HttpError(code)
            if (code == 202 || code == 204) return read(connection, null)
            return connection.inputStream.bufferedReader(UTF_8).use { read(connection, it) }
        } finally {
            connection.disconnect()
        }
    }

    fun objectRequest(url: URI, body: String? = null, contentType: String = "application/json"): JSONObject =
        request(url, body, contentType) { _, reader -> JSONObject(requireNotNull(reader).readBounded()) }
}

internal fun BufferedReader.readBounded(limit: Int = 4_000_000): String {
    val result = StringBuilder()
    val buffer = CharArray(8192)
    while (true) {
        val count = read(buffer)
        if (count < 0) return result.toString()
        if (result.length + count > limit) throw IOException("T3 response exceeded the read limit.")
        result.append(buffer, 0, count)
    }
}
