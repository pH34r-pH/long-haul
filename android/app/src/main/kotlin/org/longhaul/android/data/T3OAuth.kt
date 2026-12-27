package org.longhaul.android.data

import java.io.IOException
import java.net.InetAddress
import java.net.ServerSocket
import java.net.SocketTimeoutException
import java.net.URI
import java.net.URLDecoder
import java.net.URLEncoder
import java.nio.charset.StandardCharsets.UTF_8
import java.security.MessageDigest
import java.security.SecureRandom
import java.util.Base64
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.withContext
import org.json.JSONArray

private const val APPROVAL_WAIT_NANOS = 600_000_000_000L

/** The page the browser shows after approval: a fixed message and, for a real callback, a way back. */
internal fun callbackResponse(valid: Boolean, message: String): ByteArray {
    val back = if (valid) "<p><a href=\"longhaul://return\">Return to Long Haul</a></p>" else ""
    val body = ("<!doctype html><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width\">" +
        "<title>Long Haul</title><body style=\"font:20px system-ui;text-align:center;padding:3em 1em\"><p>$message</p>$back")
        .toByteArray(UTF_8)
    val status = if (valid) "200 OK" else "400 Bad Request"
    val head = "HTTP/1.1 $status\r\nContent-Type: text/html; charset=utf-8\r\nCache-Control: no-store\r\n" +
        "Content-Length: ${body.size}\r\nConnection: close\r\n\r\n"
    return head.toByteArray(UTF_8) + body
}

internal class T3OAuth(private val http: T3Http = T3Http()) {
    suspend fun authorize(endpoint: URI, openBrowser: suspend (URI) -> Unit): String = withContext(Dispatchers.IO) {
        val origin = endpoint.resolve("/").toString().removeSuffix("/")
        val metadata = http.objectRequest(endpoint.resolve("/.well-known/oauth-authorization-server"))
        require(metadata.getString("issuer") == origin) { "T3 OAuth issuer did not match the MCP host." }
        val registration = sameOrigin(endpoint, metadata.getString("registration_endpoint"))
        val authorization = sameOrigin(endpoint, metadata.getString("authorization_endpoint"))
        val tokenEndpoint = sameOrigin(endpoint, metadata.getString("token_endpoint"))
        val state = randomValue()
        val verifier = randomValue()
        val challenge = encode(MessageDigest.getInstance("SHA-256").digest(verifier.toByteArray(UTF_8)))
        ServerSocket(0, 4, InetAddress.getByName("127.0.0.1")).use { listener ->
            listener.soTimeout = 750
            val redirect = "http://127.0.0.1:${listener.localPort}/t3-oauth"
            val client = http.objectRequest(registration, json(
                "client_name" to "Long Haul for Android",
                "redirect_uris" to JSONArray(listOf(redirect)),
                "token_endpoint_auth_method" to "none",
                "grant_types" to JSONArray(listOf("authorization_code")),
            ).toString()).getString("client_id")
            val query = form(
                "response_type" to "code", "client_id" to client, "redirect_uri" to redirect,
                "code_challenge" to challenge, "code_challenge_method" to "S256",
                "state" to state, "resource" to endpoint.toString(),
            )
            openBrowser(URI("$authorization?$query"))
            val code = waitForCode(listener, state, origin)
            val token = http.objectRequest(tokenEndpoint, form(
                "grant_type" to "authorization_code", "client_id" to client, "code" to code,
                "redirect_uri" to redirect, "code_verifier" to verifier, "resource" to endpoint.toString(),
            ), "application/x-www-form-urlencoded")
            require(token.getString("token_type").equals("Bearer", ignoreCase = true)) { "T3 returned an unsupported credential." }
            token.getString("access_token").also { require(it.isNotBlank() && it.none(Char::isISOControl)) }
        }
    }

    private suspend fun waitForCode(listener: ServerSocket, state: String, issuer: String): String {
        val deadline = System.nanoTime() + APPROVAL_WAIT_NANOS
        while (System.nanoTime() < deadline) {
            currentCoroutineContext().ensureActive()
            val socket = try { listener.accept() } catch (_: SocketTimeoutException) { continue }
            socket.use {
                it.soTimeout = 2_000
                val query = try { readCallback(it.getInputStream().bufferedReader(UTF_8).readLine()) }
                    catch (_: IOException) { emptyMap() }
                val valid = query["state"] == state && query["iss"] == issuer
                val code = query["code"]?.takeIf { it.isNotBlank() && valid }
                val denied = valid && "error" in query
                val message = when {
                    code != null -> "T3 approval received."
                    denied -> "T3 access was declined."
                    else -> "Invalid authorization callback."
                }
                runCatching { it.getOutputStream().write(callbackResponse(valid, message)) }
                if (code != null) return code
                if (denied) throw IOException("T3 access was declined.")
            }
        }
        throw IOException("T3 approval timed out. Try connecting again.")
    }

    private fun readCallback(line: String?): Map<String, String> = runCatching {
        require(line != null && line.startsWith("GET ") && line.length <= 16_384)
        val path = URI(line.substringAfter(' ').substringBefore(' '))
        require(path.rawPath == "/t3-oauth")
        path.rawQuery.orEmpty().split('&').filter { '=' in it }.associate { field ->
            field.substringBefore('=') to URLDecoder.decode(field.substringAfter('='), UTF_8.name())
        }
    }.getOrDefault(emptyMap())

    private fun sameOrigin(endpoint: URI, value: String): URI = URI(value).also {
        require(it.scheme == endpoint.scheme && it.host == endpoint.host && it.port == endpoint.port &&
            it.userInfo == null && it.rawFragment == null && it.rawQuery == null
        ) { "T3 OAuth endpoints did not match the MCP host." }
    }

    private fun form(vararg fields: Pair<String, String>): String = fields.joinToString("&") {
        "${it.first}=${URLEncoder.encode(it.second, UTF_8.name())}"
    }

    private fun randomValue(): String = encode(ByteArray(32).also(SecureRandom()::nextBytes))

    private fun encode(bytes: ByteArray): String = Base64.getUrlEncoder().withoutPadding().encodeToString(bytes)
}
