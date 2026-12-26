package org.longhaul.android.data

import java.net.HttpURLConnection
import kotlin.coroutines.cancellation.CancellationException
import kotlinx.coroutines.CoroutineDispatcher
import kotlinx.coroutines.CoroutineStart
import kotlinx.coroutines.awaitCancellation
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

/** Blocking network work that another thread can stop by closing its connection. */
internal class NetworkCall {
    private var connection: HttpURLConnection? = null
    private var cancelled = false

    @Synchronized
    fun opened(value: HttpURLConnection) {
        ensureActive()
        connection = value
    }

    @Synchronized
    fun ensureActive() {
        if (cancelled) throw CancellationException("The request was cancelled.")
    }

    fun cancel() {
        val open = synchronized(this) {
            cancelled = true
            connection
        }
        open?.disconnect()
    }
}

/** Runs [block] on [io]. Cancelling the caller closes the connection, so a stalled read ends before its timeout. */
internal suspend fun <T> networkCall(io: CoroutineDispatcher, block: (NetworkCall) -> T): T = coroutineScope {
    val call = NetworkCall()
    // Closing a socket is network work too, so the watcher wakes on [io] and never on the main thread.
    val watcher = launch(io, start = CoroutineStart.UNDISPATCHED) {
        try {
            awaitCancellation()
        } finally {
            call.cancel()
        }
    }
    try {
        withContext(io) { block(call) }
    } finally {
        watcher.cancel()
    }
}
