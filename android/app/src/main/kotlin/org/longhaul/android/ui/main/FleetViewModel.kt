package org.longhaul.android.ui.main

import android.app.Application
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import java.io.IOException
import java.net.ConnectException
import java.net.SocketTimeoutException
import java.net.UnknownHostException
import kotlin.coroutines.cancellation.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.longhaul.android.BuildConfig
import org.longhaul.android.data.FleetClient
import org.longhaul.android.data.TailnetPeer
import org.longhaul.android.data.T3HttpError
import org.longhaul.android.data.Vessel
import org.longhaul.android.data.fleetEndpoint

internal class FleetViewModel(app: Application) : AndroidViewModel(app) {
    private val prefs = app.getSharedPreferences("long-haul", 0)
    private val client = FleetClient()
    private var polling: Job? = null
    private var visible = false

    var url by mutableStateOf(prefs.getString("fleet-url", "").orEmpty())
        private set
    var draft by mutableStateOf(url)
    var editing by mutableStateOf(url.isEmpty())
        private set
    var vessels by mutableStateOf<List<Vessel>>(emptyList())
        private set
    var peers by mutableStateOf<List<TailnetPeer>>(emptyList())
        private set
    var loaded by mutableStateOf(false)
        private set
    var error by mutableStateOf<String?>(null)
        private set

    fun edit() { draft = url; editing = true; error = null }

    fun save() {
        val endpoint = runCatching { fleetEndpoint(draft, BuildConfig.DEBUG) }.getOrElse { error = it.message; return }
        url = endpoint.resolve("/").toString().removeSuffix("/")
        draft = url
        prefs.edit().putString("fleet-url", url).apply()
        editing = false; error = null; vessels = emptyList(); loaded = false
        setVisible(visible)
    }

    /** Poll only while the Fleet tab is on screen. */
    fun setVisible(value: Boolean) {
        visible = value
        polling?.cancel()
        if (!value || url.isEmpty() || editing) return
        polling = viewModelScope.launch {
            while (isActive) {
                refresh()
                delay(10_000)
            }
        }
    }

    private suspend fun refresh() {
        try {
            val endpoint = fleetEndpoint(url, BuildConfig.DEBUG)
            vessels = withContext(Dispatchers.IO) { client.fetch(endpoint) }
            peers = withContext(Dispatchers.IO) { runCatching { client.peers(endpoint) }.getOrDefault(peers) }
            error = null
            loaded = true
        } catch (cancel: CancellationException) {
            throw cancel
        } catch (failure: Exception) {
            error = message(failure)
        }
    }

    private fun message(failure: Exception) = when {
        failure is T3HttpError && failure.status == 401 -> "Fleet doesn’t recognise this phone. Is Tailscale on?"
        failure is T3HttpError && failure.status == 403 -> "Your tailnet account isn’t allowed to view this fleet."
        failure is T3HttpError -> "Fleet had a problem (HTTP ${failure.status})."
        failure is UnknownHostException || failure is ConnectException || failure is SocketTimeoutException ->
            "Couldn’t reach Fleet. Check that Tailscale is on and the service is running."
        failure is IOException -> "Fleet returned something unexpected."
        else -> failure.message ?: "Couldn’t read the Fleet inventory."
    }
}
