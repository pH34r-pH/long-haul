package org.longhaul.android.data

internal data class Project(val id: String, val title: String)
internal data class Model(val providerId: String, val provider: String, val id: String, val label: String) {
    val name: String get() = "$provider · $label"
}
internal data class ThreadRef(val id: String, val title: String)
internal data class ThreadSummary(
    val id: String, val projectId: String?, val title: String, val status: String,
    val settled: Boolean, val snoozed: Boolean, val updatedAt: String?, val openPullRequests: Int,
)
internal data class ThreadItem(
    val id: String, val position: Int, val type: String, val title: String?, val text: String?,
    val status: String, val truncated: Boolean,
)
internal data class ThreadPage(
    val thread: ThreadRef, val projectId: String?, val model: String?, val status: String,
    val items: List<ThreadItem>, val older: Int?, val next: Int?,
)

/** New work runs unattended: T3 auto-approves the agent's actions in these threads. */
internal const val RUNTIME_MODE = "full-access"

internal class T3Chat(private val mcp: T3Mcp) {
    suspend fun projects(): List<Project> = mcp.tool("t3_project_list", json("limit" to 100))
        .getJSONArray("projects").objects().map { Project(it.getString("id"), it.getString("title")) }

    suspend fun models(): List<Model> = mcp.tool("orchestrator_capabilities").getJSONArray("providers").objects().flatMap { provider ->
        val instance = provider.getString("providerInstanceId")
        val label = provider.stringOrNull("displayName") ?: provider.getString("driverKind")
        provider.optJSONArray("models").objects().map { entry ->
            val id = entry.getString("id")
            Model(instance, label, id, entry.stringOrNull("label") ?: id)
        }
    }

    /** Recent threads across every project, newest first. */
    suspend fun inbox(): List<ThreadSummary> = mcp.tool("t3_thread_list", json("allProjects" to true, "limit" to 60))
        .getJSONArray("threads").objects().map {
            ThreadSummary(
                id = it.getString("threadId"), projectId = it.stringOrNull("projectId"),
                title = it.getString("title"), status = it.optString("status", "idle"),
                settled = it.optBoolean("settled"), snoozed = it.optBoolean("snoozed"),
                updatedAt = it.stringOrNull("updatedAt"), openPullRequests = it.optInt("openPullRequestCount"),
            )
        }

    suspend fun read(threadId: String, before: Int? = null, after: Int? = null): ThreadPage {
        val result = mcp.tool("t3_thread_read", json(
            "threadId" to threadId, "view" to "activity", "limit" to 60,
            "maxCharsPerItem" to 12_000, "beforePosition" to before, "afterPosition" to after,
        ))
        val thread = result.getJSONObject("thread")
        val items = result.getJSONArray("items").objects().map {
            ThreadItem(it.getString("itemId"), it.getInt("position"), it.getString("type"),
                it.stringOrNull("title"), it.stringOrNull("text"), it.optString("status"), it.optBoolean("textTruncated"))
        }
        val older = if (result.isNull("earlierPosition")) null else result.getInt("earlierPosition")
        val next = if (result.isNull("nextPosition")) null else result.getInt("nextPosition")
        val status = result.optJSONArray("recentRuns").objects().firstOrNull()?.stringOrNull("status") ?: thread.optString("status", "idle")
        return ThreadPage(
            ThreadRef(threadId, thread.getString("title")), thread.stringOrNull("projectId"),
            thread.stringOrNull("model"), status, items, older, next,
        )
    }

    suspend fun launch(project: Project, model: Model, title: String, text: String, requestId: String): ThreadRef {
        val result = mcp.tool("t3_thread_launch", json(
            "projectId" to project.id, "title" to title, "message" to text,
            "runtimeMode" to RUNTIME_MODE, "clientRequestId" to requestId,
            "modelSelection" to json("instanceId" to model.providerId, "model" to model.id),
        ))
        return ThreadRef(result.getString("threadId"), title)
    }

    suspend fun send(thread: ThreadRef, text: String, requestId: String) {
        mcp.tool("t3_thread_send", json(
            "threadId" to thread.id, "message" to text, "mode" to "queue", "clientRequestId" to requestId,
        ))
    }
}
