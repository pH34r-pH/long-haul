package org.longhaul.android.ui.main

import android.app.Application
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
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
import org.json.JSONException
import org.longhaul.android.BuildConfig
import org.longhaul.android.data.FlashClient
import org.longhaul.android.data.PhoneIdentity
import org.longhaul.android.data.T3HttpError
import org.longhaul.android.data.fleetEndpoint

/** Enrolment, browser-session pairing and the toy compute loop for this phone. */
internal class FlashViewModel(private val app: Application) : AndroidViewModel(app) {
    private val prefs = app.getSharedPreferences("long-haul", 0)
    private val phone = PhoneIdentity(app)
    private var loop: Job? = null
    private var foreground = false

    var enrolled by mutableStateOf(prefs.getBoolean("enrolled", false))
        private set
    var contributing by mutableStateOf(false)
        private set
    var accepted by mutableIntStateOf(0)
        private set
    var busy by mutableStateOf(false)
        private set
    var message by mutableStateOf<String?>(null)
        private set
    var pairMessage by mutableStateOf<String?>(null)
        private set
    var code by mutableStateOf("")

    private fun client(): FlashClient? =
        runCatching { FlashClient(fleetEndpoint(prefs.getString("fleet-url", "").orEmpty(), BuildConfig.DEBUG)) }.getOrNull()

    val configured: Boolean get() = client() != null

    fun enroll() {
        val client = client() ?: run { message = "Set the Fleet address on the Fleet tab first."; return }
        run(onError = { message = it }) {
            withContext(Dispatchers.IO) { client.enroll(phone) }
            enrolled = true
            prefs.edit().putBoolean("enrolled", true).putInt(REPORTED, BuildConfig.VERSION_CODE).apply()
            message = "This phone is enrolled."
        }
    }

    /** An updated app may describe the phone better than the enrolment on file, so report it once per build. */
    private fun refreshHardware() {
        if (!enrolled || prefs.getInt(REPORTED, 0) == BuildConfig.VERSION_CODE) return
        val client = client() ?: return
        viewModelScope.launch {
            try {
                withContext(Dispatchers.IO) { client.enroll(phone) }
                prefs.edit().putInt(REPORTED, BuildConfig.VERSION_CODE).apply()
            } catch (cancel: CancellationException) {
                throw cancel
            } catch (failure: Exception) {
                // Tried again the next time the app comes forward.
            }
        }
    }

    fun pair() {
        val client = client() ?: run { pairMessage = "Set the Fleet address first."; return }
        if (code.isBlank()) { pairMessage = "Enter the code from flash.tyharbin.com."; return }
        run(onError = { pairMessage = it }) {
            val linked = withContext(Dispatchers.IO) { client.pair(phone, code) }
            enrolled = true
            prefs.edit().putBoolean("enrolled", true).apply()
            code = ""
            pairMessage = "Linked. This phone now shows $linked earlier ${if (linked == 1) "session" else "sessions"}."
        }
    }

    fun toggleContributing(on: Boolean) {
        contributing = on
        restartLoop()
    }

    fun setForeground(value: Boolean) {
        foreground = value
        if (value) refreshHardware()
        restartLoop()
    }

    private fun restartLoop() {
        loop?.cancel()
        if (!contributing || !foreground || !enrolled) return
        val client = client() ?: return
        loop = viewModelScope.launch {
            while (isActive) {
                try {
                    withContext(Dispatchers.IO) { client.complete(phone, client.claim()) }
                    accepted += 1
                    message = null
                } catch (cancel: CancellationException) {
                    throw cancel
                } catch (failure: Exception) {
                    message = friendly(failure)
                    contributing = false
                    return@launch
                }
                delay(5_000)
            }
        }
    }

    private fun run(onError: (String) -> Unit, block: suspend () -> Unit) {
        if (busy) return
        busy = true
        viewModelScope.launch {
            try {
                block()
            } catch (cancel: CancellationException) {
                throw cancel
            } catch (failure: Exception) {
                onError(friendly(failure))
            } finally {
                busy = false
            }
        }
    }

    private fun friendly(failure: Exception): String = when (failure) {
        is T3HttpError -> STATUS_MESSAGES[failure.status] ?: UNEXPECTED
        is UnknownHostException, is ConnectException, is SocketTimeoutException -> "Couldn’t reach Fleet. Check that Tailscale is on."
        is JSONException, is IOException -> UNEXPECTED
        else -> failure.message ?: "Something went wrong."
    }

    private companion object {
        const val UNEXPECTED = "Fleet returned something unexpected."
        const val REPORTED = "hardware-reported"
        val STATUS_MESSAGES = mapOf(
            404 to "That code isn’t valid or has expired. Make a new one on the website.",
            429 to "Too many tries. Wait a few minutes.",
            403 to "Your tailnet account can’t do that on this Fleet host.",
            409 to "That phone id belongs to another device.",
            401 to "Fleet doesn’t recognise this phone. Is Tailscale on?",
        )
    }
}
