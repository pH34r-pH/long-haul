package org.longhaul.android.data

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class T3OAuthTest {
    private fun parts(valid: Boolean) =
        callbackResponse(valid, "T3 approval received.").toString(Charsets.UTF_8).split("\r\n\r\n", limit = 2)

    @Test fun aRealCallbackOffersTheWayBack() {
        val (head, body) = parts(true)
        assertTrue(head.startsWith("HTTP/1.1 200 OK\r\n"))
        assertTrue(body.contains("href=\"longhaul://return\""))
        assertEquals(body.toByteArray(Charsets.UTF_8).size, head.substringAfter("Content-Length: ").substringBefore("\r\n").toInt())
    }

    @Test fun anInvalidCallbackDoesNot() {
        val (head, body) = parts(false)
        assertTrue(head.startsWith("HTTP/1.1 400 Bad Request\r\n"))
        assertFalse(body.contains("longhaul://"))
    }
}
