package org.longhaul.android.ui.main

import android.app.Application
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import java.io.IOException
import kotlin.coroutines.cancellation.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.longhaul.android.BuildConfig
import org.longhaul.android.data.DeployClient
import org.longhaul.android.data.DeployPlan
import org.longhaul.android.data.DeployRun
import org.longhaul.android.data.T3HttpError
import org.longhaul.android.data.fleetEndpoint

/** One device at a time: review the Fleet host's plan, run it, and follow its progress. */
internal class DeployViewModel(app: Application) : AndroidViewModel(app) {
    private val prefs = app.getSharedPreferences("long-haul", 0)

    var target by mutableStateOf<String?>(null)
        private set
    var plan by mutableStateOf<DeployPlan?>(null)
        private set
    var run by mutableStateOf<DeployRun?>(null)
        private set
    var busy by mutableStateOf(false)
        private set
    var error by mutableStateOf<String?>(null)
        private set

    fun review(peer: String) = work {
        target = peer; plan = null; run = null
        val client = client()
        plan = withContext(Dispatchers.IO) { client.plan(peer) }
    }

    /** [kind] is "deploy" (also used to update in place) or "undo". */
    fun start(kind: String) {
        val peer = target ?: return
        val reviewed = plan ?: return
        work {
            val client = client()
            val id = withContext(Dispatchers.IO) { client.start(peer, reviewed.hash, kind) }
            plan = null
            do {
                val latest = withContext(Dispatchers.IO) { client.run(id) }
                run = latest
                if (latest.running) delay(1_500)
            } while (latest.running)
        }
    }

    private fun client() = DeployClient(fleetEndpoint(prefs.getString("fleet-url", "").orEmpty(), BuildConfig.DEBUG))

    private fun work(block: suspend () -> Unit) {
        if (busy) return
        busy = true; error = null
        viewModelScope.launch {
            try {
                block()
            } catch (cancel: CancellationException) {
                throw cancel
            } catch (failure: Exception) {
                error = message(failure)
            } finally {
                busy = false
            }
        }
    }

    private fun message(failure: Exception): String = when (failure) {
        is T3HttpError -> STATUS_MESSAGES[failure.status] ?: "Fleet had a problem (HTTP ${failure.status})."
        is IOException -> "Lost contact with Fleet. A run that already started carries on there."
        else -> "Fleet returned something unexpected."
    }

    private companion object {
        val STATUS_MESSAGES = mapOf(
            403 to "This Fleet host doesn’t let your phone deploy.",
            404 to "Fleet no longer sees that device.",
            409 to "The plan changed, or another run is in progress. Review it again.",
        )
    }
}
