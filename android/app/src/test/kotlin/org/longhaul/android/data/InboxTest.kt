package org.longhaul.android.data

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class InboxTest {
    private fun thread(id: String, status: String, settled: Boolean = false, snoozed: Boolean = false) =
        ThreadSummary(id, "p", id, status, settled, snoozed, null, 0)

    @Test
    fun groupsWaitingAndUnsettledFailuresAsNeedingAttention() {
        val inbox = groupInbox(listOf(
            thread("a", "waiting"), thread("b", "running"), thread("c", "failed"),
            thread("d", "failed", settled = true), thread("e", "completed"), thread("f", "queued"),
        ))
        assertEquals(listOf("a", "c"), inbox.needsYou.map { it.id })
        assertEquals(listOf("b", "f"), inbox.running.map { it.id })
        assertEquals(listOf("d", "e"), inbox.recent.map { it.id })
    }

    @Test
    fun hidesSnoozedThreadsAndCapsRecent() {
        val inbox = groupInbox(listOf(thread("s", "waiting", snoozed = true)) + (1..20).map { thread("r$it", "completed") }, recentLimit = 5)
        assertTrue(inbox.needsYou.isEmpty())
        assertEquals(5, inbox.recent.size)
    }

    @Test
    fun foldsToolActivityBetweenMessages() {
        fun item(id: String, type: String, position: Int) = ThreadItem(id, position, type, null, null, "completed", false)
        val entries = groupTranscript(listOf(
            item("u", "user_message", 1), item("t1", "command_execution", 2), item("t2", "file_change", 3),
            item("a", "assistant_message", 4), item("t3", "command_execution", 5),
        ))
        assertEquals(listOf("u", "steps-t1", "a", "steps-t3"), entries.map { it.key })
        assertEquals(2, (entries[1] as TranscriptEntry.Steps).items.size)
    }
}
