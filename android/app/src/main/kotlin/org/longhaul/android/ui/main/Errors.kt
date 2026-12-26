package org.longhaul.android.ui.main

import java.io.IOException
import java.net.ConnectException
import java.net.SocketTimeoutException
import java.net.UnknownHostException
import javax.net.ssl.SSLException
import org.json.JSONException
import org.longhaul.android.data.T3HttpError

/** Turns failures into sentences a person can act on; raw exception text never reaches the screen. */
internal fun friendly(failure: Throwable): String = when (failure) {
    is T3HttpError -> when (failure.status) {
        401, 403 -> "T3 declined the request. Connect again to approve this phone."
        404 -> "T3 couldn’t find that. It may have been removed."
        in 500..599 -> "T3 had a problem (HTTP ${failure.status}). Try again in a moment."
        else -> "T3 returned HTTP ${failure.status}."
    }
    is UnknownHostException, is ConnectException, is SocketTimeoutException ->
        "Couldn’t reach T3. Check that Tailscale is on and the host is awake."
    is SSLException -> "The secure connection to T3 failed. Use the host’s Tailscale HTTPS address."
    is JSONException -> "T3 sent a reply this app doesn’t understand. Update Long Haul or T3 Code."
    is IllegalArgumentException, is IllegalStateException -> failure.message ?: GENERIC
    is IOException -> failure.message?.takeIf { it.startsWith("T3") } ?: GENERIC
    else -> GENERIC
}

private const val GENERIC = "Something went wrong talking to T3. Try again."
