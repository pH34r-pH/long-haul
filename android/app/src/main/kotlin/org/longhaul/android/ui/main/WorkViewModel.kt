package org.longhaul.android.ui.main

import android.app.Application
import android.content.Intent
import android.net.Uri
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import java.util.UUID
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.longhaul.android.ApprovalService
import org.longhaul.android.BuildConfig
import org.longhaul.android.data.Inbox
import org.longhaul.android.data.MAX_PROMPT_CHARS
import org.longhaul.android.data.Model
import org.longhaul.android.data.Project
import org.longhaul.android.data.Selection
import org.longhaul.android.data.T3Chat
import org.longhaul.android.data.T3HttpError
import org.longhaul.android.data.T3Mcp
import org.longhaul.android.data.T3OAuth
import org.longhaul.android.data.ThreadItem
import org.longhaul.android.data.ThreadPage
import org.longhaul.android.data.ThreadRef
import org.longhaul.android.data.ThreadSummary
import org.longhaul.android.data.TokenStore
import org.longhaul.android.data.Workflow
import org.longhaul.android.data.activeStatuses
import org.longhaul.android.data.effortOf
import org.longhaul.android.data.groupInbox
import org.longhaul.android.data.matches
import org.longhaul.android.data.select
import org.longhaul.android.data.t3Endpoint

internal enum class Connection { Offline, Restoring, Authorizing, Connected }
internal enum class Route { Inbox, Thread, Form, Settings }

internal class WorkViewModel(private val app: Application) : AndroidViewModel(app) {
    private val prefs = app.getSharedPreferences("long-haul", 0)
    private val tokens = TokenStore(app)

    var endpoint by mutableStateOf(prefs.getString("mcp-url", "").orEmpty())
    var connection by mutableStateOf(Connection.Offline)
        private set
    var error by mutableStateOf<String?>(null)
        private set
    var sending by mutableStateOf(false)
        private set
    var projects by mutableStateOf<List<Project>>(emptyList())
        private set
    var models by mutableStateOf<List<Model>>(emptyList())
        private set
    var project by mutableStateOf<Project?>(null)
        private set
    var model by mutableStateOf<Model?>(null)
        private set
    private var effort by mutableStateOf(prefs.getString("effort", null))
    /** What new work will run with. */
    val newRun: Selection? get() = model?.let { select(it, null, effort) }

    var inbox by mutableStateOf(Inbox())
        private set
    var inboxLoaded by mutableStateOf(false)
        private set
    var route by mutableStateOf(Route.Inbox)
        private set
    var workflow by mutableStateOf<Workflow?>(null)
        private set
    val formValues = mutableStateMapOf<String, String>()
    var prompt by mutableStateOf("")
    var reply by mutableStateOf("")

    var thread by mutableStateOf<ThreadRef?>(null)
        private set
    var threadProjectId by mutableStateOf<String?>(null)
        private set
    private var threadRun by mutableStateOf<Selection?>(null)
    private var nextRun by mutableStateOf<Selection?>(null)
    private var reportedModel: String? = null
    /** What the open thread's next reply will run with: a change made here, otherwise what T3 reports. */
    val replyRun: Selection? get() = nextRun ?: threadRun
    var items by mutableStateOf<List<ThreadItem>>(emptyList())
        private set
    var status by mutableStateOf("idle")
        private set
    var older by mutableStateOf<Int?>(null)
        private set
    var syncError by mutableStateOf<String?>(null)
        private set

    private val approval = Intent(app, ApprovalService::class.java)
    private var api: T3Chat? = null
    private var connecting: Job? = null
    private var watch: Job? = null
    private var visible = false
    private var listShown = false
    private data class Submission(val target: String, val text: String, val id: String = UUID.randomUUID().toString())
    private var retry: Submission? = null

    init {
        restore()
    }

    fun projectName(id: String?): String? = projects.firstOrNull { it.id == id }?.title

    // Connection

    private fun restore() {
        val uri = runCatching { t3Endpoint(endpoint, BuildConfig.DEBUG) }.getOrNull() ?: return
        val token = tokens.load(uri.toString()) ?: return
        connection = Connection.Restoring
        connecting = viewModelScope.launch {
            try {
                attach(T3Chat(T3Mcp(uri, token)))
            } catch (cancel: CancellationException) {
                throw cancel
            } catch (failure: Exception) {
                if (failure is T3HttpError && failure.status == 401) tokens.clear()
                connection = Connection.Offline
                error = if (failure is T3HttpError && failure.status == 401) "T3 approval expired. Connect again." else friendly(failure)
            }
        }
    }

    fun connect() {
        if (connection != Connection.Offline) return
        error = null
        connection = Connection.Authorizing
        connecting = viewModelScope.launch {
            try {
                val uri = t3Endpoint(endpoint, BuildConfig.DEBUG)
                val token = T3OAuth().authorize(uri) { url ->
                    withContext(Dispatchers.Main) {
                        // Started while we are still in front, so we stay awake behind the browser.
                        app.startService(approval)
                        app.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url.toString())).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
                    }
                }
                endpoint = uri.toString()
                prefs.edit().putString("mcp-url", endpoint).apply()
                tokens.save(endpoint, token)
                attach(T3Chat(T3Mcp(uri, token)))
            } catch (cancel: CancellationException) {
                connection = Connection.Offline
                throw cancel
            } catch (failure: Exception) {
                connection = Connection.Offline
                error = friendly(failure)
            } finally {
                app.stopService(approval)
            }
        }
    }

    fun cancelConnect() {
        if (connection == Connection.Authorizing || connection == Connection.Restoring) connecting?.cancel()
        connection = Connection.Offline
    }

    private suspend fun attach(client: T3Chat) {
        projects = client.projects()
        models = client.models()
        api = client
        project = projects.firstOrNull { it.id == prefs.getString("project", null) } ?: projects.firstOrNull()
        model = models.firstOrNull { "${it.providerId}/${it.id}" == prefs.getString("model", null) } ?: models.firstOrNull()
        connection = Connection.Connected
        route = Route.Inbox
        restartWatch()
    }

    fun disconnect() {
        watch?.cancel()
        api = null
        tokens.clear()
        connection = Connection.Offline
        route = Route.Inbox
        inbox = Inbox()
        inboxLoaded = false
        closeThread()
        projects = emptyList()
        models = emptyList()
        project = null
        model = null
        prompt = ""
        retry = null
        error = null
    }

    private fun expire() {
        watch?.cancel()
        api = null
        tokens.clear()
        connection = Connection.Offline
        error = "T3 approval expired. Connect again."
    }

    // Navigation and defaults

    fun chooseProject(value: Project) {
        project = value
        prefs.edit().putString("project", value.id).apply()
    }

    fun chooseNewRun(value: Selection) {
        val chosen = models.firstOrNull { it.matches(value) } ?: return
        model = chosen
        effort = effortOf(value, chosen) ?: effort
        prefs.edit().putString("model", "${chosen.providerId}/${chosen.id}").putString("effort", effort).apply()
    }

    /** Takes effect when the next reply is sent. */
    fun chooseReplyRun(value: Selection) {
        nextRun = value.takeIf { it != threadRun }
    }

    fun openSettings() {
        error = null
        route = Route.Settings
        restartWatch()
    }

    fun startWorkflow(value: Workflow) {
        error = null
        workflow = value
        formValues.clear()
        route = Route.Form
        restartWatch()
    }

    fun openThread(summary: ThreadSummary) = open(ThreadRef(summary.id, summary.title))

    private fun open(value: ThreadRef) {
        closeThread()
        error = null
        thread = value
        route = Route.Thread
        restartWatch()
    }

    private fun closeThread() {
        thread = null
        threadProjectId = null
        threadRun = null
        nextRun = null
        reportedModel = null
        items = emptyList()
        older = null
        status = "idle"
        syncError = null
        reply = ""
    }

    fun back() {
        if (route == Route.Thread) closeThread()
        error = null
        route = Route.Inbox
        restartWatch()
    }

    fun setVisible(value: Boolean) {
        visible = value
        restartWatch()
    }

    /** On wide screens the inbox stays beside an open thread, so it has to keep up as well. */
    fun showListBesideDetail(value: Boolean) {
        if (listShown == value) return
        listShown = value
        restartWatch()
    }

    // Sync

    private fun restartWatch() {
        watch?.cancel()
        val client = api ?: return
        if (!visible) return
        val current = thread
        watch = viewModelScope.launch {
            if (route == Route.Inbox || listShown) launch { watchInbox(client) }
            if (route == Route.Thread && current != null) launch { watchThread(client, current) }
        }
    }

    private suspend fun watchInbox(client: T3Chat) {
        while (true) {
            val ok = sync { inbox = groupInbox(client.inbox()); inboxLoaded = true }
            delay(if (!ok) 8_000 else if (inbox.running.isNotEmpty()) 4_000 else 10_000)
        }
    }

    private suspend fun watchThread(client: T3Chat, current: ThreadRef) {
        while (true) {
            val ok = sync { readNew(client, current) }
            if (ok) readRun(client, current.id)
            delay(if (!ok) 5_000 else if (status in activeStatuses) 1_500 else 4_000)
        }
    }

    /** First visit reads the newest page; later polls read only what follows, re-reading a few items that may still be growing. */
    private suspend fun readNew(client: T3Chat, current: ThreadRef) {
        val last = items.lastOrNull()?.position
        var cursor = last?.let { maxOf(-1, it - OVERLAP) }
        var page = client.read(current.id, after = cursor)
        while (true) {
            if (thread?.id != current.id) return
            apply(page, initial = last == null)
            val next = page.next ?: break
            if (cursor == null || next <= cursor) break
            cursor = next
            page = client.read(current.id, after = cursor)
        }
    }

    /** Asks T3 for the thread's options on opening it, and again if its model changes elsewhere. */
    private suspend fun readRun(client: T3Chat, id: String) {
        if (threadRun != null && (reportedModel == null || threadRun?.model == reportedModel)) return
        try {
            val run = client.selection(id)
            if (thread?.id == id) threadRun = run
        } catch (cancel: CancellationException) {
            throw cancel
        } catch (failure: Exception) {
            if (thread?.id == id) syncError = "Couldn’t read this thread’s model settings."
        }
    }

    private fun apply(page: ThreadPage, initial: Boolean) {
        thread = page.thread
        threadProjectId = page.projectId
        reportedModel = page.model
        status = page.status
        merge(page.items)
        if (initial) older = page.older
    }

    private suspend fun sync(block: suspend () -> Unit): Boolean = try {
        block()
        syncError = null
        true
    } catch (cancel: CancellationException) {
        throw cancel
    } catch (failure: Exception) {
        if (failure is T3HttpError && failure.status == 401) expire() else syncError = "Can’t reach T3 right now. Retrying…"
        false
    }

    fun loadOlder() {
        val client = api ?: return
        val current = thread ?: return
        val before = older ?: return
        viewModelScope.launch {
            runCatching { client.read(current.id, before) }.onSuccess { page ->
                if (thread?.id != current.id) return@onSuccess
                merge(page.items)
                older = page.older
            }.onFailure { if (it is CancellationException) throw it else error = friendly(it) }
        }
    }

    private fun merge(incoming: List<ThreadItem>) {
        items = (items + incoming).associateBy { it.id }.values.sortedBy { it.position }
    }

    // Sending

    fun submitWorkflow() {
        val chosen = workflow ?: return
        val values = formValues.toMap()
        chosen.problem(values)?.let { error = it; return }
        launchThread(chosen.threadTitle(values), chosen.prompt(values))
    }

    fun ask() {
        val text = prompt.trim()
        if (text.isEmpty()) return
        launchThread(text.lineSequence().first().take(72), text) { prompt = "" }
    }

    private fun launchThread(title: String, text: String, onSent: () -> Unit = {}) = perform {
        val client = api ?: return@perform
        val target = project ?: throw IllegalStateException("Choose a project for new work.")
        val run = newRun ?: throw IllegalStateException("Choose a model.")
        require(text.length <= MAX_PROMPT_CHARS) { "That is too long to send. Shorten it below 100,000 characters." }
        val submission = submission("launch:${target.id}:$run", text)
        val created = client.launch(target, run, title, text, submission.id)
        retry = null
        onSent()
        open(created)
    }

    fun sendReply() {
        val text = reply.trim()
        val current = thread ?: return
        if (text.isEmpty()) return
        perform {
            val client = api ?: return@perform
            require(text.length <= MAX_PROMPT_CHARS) { "That is too long to send. Shorten it below 100,000 characters." }
            applyRun(client, current.id)
            client.send(current, text, submission("thread:${current.id}", text).id)
            retry = null
            reply = ""
            restartWatch()
        }
    }

    private suspend fun applyRun(client: T3Chat, id: String) {
        val change = nextRun ?: return
        client.configure(id, change)
        if (thread?.id != id) return
        threadRun = change
        reportedModel = change.model
        if (nextRun == change) nextRun = null
    }

    /** Reuses the request id after a failed send so T3 can de-duplicate a retry of the same message. */
    private fun submission(target: String, text: String): Submission =
        retry?.takeIf { it.target == target && it.text == text } ?: Submission(target, text).also { retry = it }

    private fun perform(block: suspend () -> Unit) {
        if (sending) return
        sending = true
        error = null
        viewModelScope.launch {
            try {
                block()
            } catch (cancel: CancellationException) {
                throw cancel
            } catch (failure: Exception) {
                if (failure is T3HttpError && failure.status == 401) expire() else error = friendly(failure)
            } finally {
                sending = false
            }
        }
    }

    private companion object {
        const val OVERLAP = 3
    }
}
