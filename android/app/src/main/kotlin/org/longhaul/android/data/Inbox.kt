package org.longhaul.android.data

internal val activeStatuses = setOf("preparing", "queued", "pending", "starting", "running")
private val attentionStatuses = setOf("failed", "interrupted")

internal data class Inbox(
    val needsYou: List<ThreadSummary> = emptyList(),
    val running: List<ThreadSummary> = emptyList(),
    val recent: List<ThreadSummary> = emptyList(),
) {
    val isEmpty: Boolean get() = needsYou.isEmpty() && running.isEmpty() && recent.isEmpty()
}

/** Groups T3's newest-first thread list into the Work inbox sections. */
internal fun groupInbox(threads: List<ThreadSummary>, recentLimit: Int = 15): Inbox {
    val visible = threads.filterNot { it.snoozed }
    val needsYou = visible.filter { it.status == "waiting" || (it.status in attentionStatuses && !it.settled) }
    val running = visible.filter { it.status in activeStatuses }
    val grouped = (needsYou + running).map { it.id }.toSet()
    return Inbox(needsYou, running, visible.filterNot { it.id in grouped }.take(recentLimit))
}

internal val messageTypes = setOf("user_message", "assistant_message")

internal sealed interface TranscriptEntry {
    val key: String
    data class Message(val item: ThreadItem) : TranscriptEntry { override val key get() = item.id }
    data class Steps(val items: List<ThreadItem>) : TranscriptEntry { override val key get() = "steps-" + items.first().id }
}

/** Keeps messages as-is and folds each run of tool activity between them into one entry. */
internal fun groupTranscript(items: List<ThreadItem>): List<TranscriptEntry> {
    val entries = mutableListOf<TranscriptEntry>()
    val pending = mutableListOf<ThreadItem>()
    fun flush() {
        if (pending.isNotEmpty()) entries += TranscriptEntry.Steps(pending.toList())
        pending.clear()
    }
    for (item in items) {
        if (item.type in messageTypes) {
            flush()
            entries += TranscriptEntry.Message(item)
        } else {
            pending += item
        }
    }
    flush()
    return entries
}

internal fun ThreadItem.label(): String =
    title ?: type.replace('_', ' ').replaceFirstChar(Char::uppercaseChar)
