package org.longhaul.android.ui.main

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.text.selection.SelectionContainer
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.text.style.TextOverflow
import org.longhaul.android.data.ThreadItem
import org.longhaul.android.data.TranscriptEntry
import org.longhaul.android.data.activeStatuses
import org.longhaul.android.data.groupTranscript
import org.longhaul.android.data.label
import org.longhaul.android.ui.markdown.MarkdownText
import org.longhaul.android.ui.theme.LhIcons
import org.longhaul.android.ui.theme.Sharp
import org.longhaul.android.ui.theme.Size
import org.longhaul.android.ui.theme.Space

@Composable
internal fun ThreadScreen(work: WorkViewModel) {
    val subtitle = listOfNotNull(work.projectName(work.threadProjectId), work.status.replace('_', ' '))
        .joinToString(" · ")
    Column(Modifier.fillMaxSize()) {
        TopBar(work.thread?.title ?: "Thread", subtitle, work::back)
        when (work.status) {
            "waiting" -> Banner("Waiting for your reply")
            "failed" -> Banner("This run failed. Reply to retry or steer it.")
        }
        work.syncError?.let { Row(Modifier.padding(horizontal = Space.block)) { ErrorLine(it) } }
        Transcript(work, Modifier.weight(1f))
        Rail()
        work.error?.let { Row(Modifier.padding(horizontal = Space.block)) { ErrorLine(it) } }
        Composer(work.reply, { work.reply = it }, "Reply or steer…", work.sending, work::sendReply) {
            RunControls(work.models, work.replyRun, !work.sending, work::chooseReplyRun)
        }
    }
}

@Composable
private fun Transcript(work: WorkViewModel, modifier: Modifier) {
    val entries = groupTranscript(work.items)
    val listState = rememberLazyListState()
    val lead = if (work.older == null) 0 else 1
    LaunchedEffect(work.thread?.id, entries.lastOrNull()?.key, work.items.lastOrNull()?.text?.length) {
        if (entries.isNotEmpty()) listState.scrollToItem(entries.size - 1 + lead)
    }
    LazyColumn(modifier.fillMaxWidth().padding(horizontal = Space.block), state = listState,
        verticalArrangement = Arrangement.spacedBy(Space.block)) {
        if (work.older != null) item("older") {
            QuietButton(onClick = work::loadOlder) { Text("Load earlier activity") }
        }
        if (entries.isEmpty()) item("loading") {
            Text("Loading…", color = MaterialTheme.colorScheme.onSurfaceVariant, modifier = Modifier.padding(top = Space.section))
        }
        items(entries, key = { it.key }) { entry ->
            when (entry) {
                is TranscriptEntry.Message -> MessageBlock(entry.item)
                is TranscriptEntry.Steps -> StepsRow(entry.items)
            }
        }
    }
}

@Composable
private fun MessageBlock(item: ThreadItem) {
    if (item.type == "user_message") {
        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.End) {
            Surface(color = MaterialTheme.colorScheme.secondaryContainer, shape = Sharp, modifier = Modifier.padding(start = Space.major)) {
                SelectionContainer {
                    MarkdownText(item.text.orEmpty(), Modifier.padding(horizontal = Space.block, vertical = Space.inner), keepLineBreaks = true)
                }
            }
        }
        return
    }
    Column(verticalArrangement = Arrangement.spacedBy(Space.tight)) {
        MetaText("Agent", color = MaterialTheme.colorScheme.primary)
        SelectionContainer { MarkdownText(item.text.orEmpty(), Modifier.fillMaxWidth(), streaming = item.status in activeStatuses) }
        if (item.truncated) {
            Text("This message is longer than the app shows. Open it in T3 Code for the rest.",
                style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
        }
    }
}

/** One collapsible line for a run of tool activity, e.g. "6 steps · Ran tests". */
@Composable
private fun StepsRow(steps: List<ThreadItem>) {
    var open by rememberSaveable(steps.first().id) { mutableStateOf(false) }
    val summary = "${steps.size} ${if (steps.size == 1) "step" else "steps"} · ${steps.last().label()}"
    Column(verticalArrangement = Arrangement.spacedBy(Space.tight)) {
        SecondaryButton(onClick = { open = !open }) {
            Icon(LhIcons.Right, contentDescription = null,
                modifier = Modifier.size(Size.icon).graphicsLayer { rotationZ = if (open) 90f else 0f })
            Text(summary, maxLines = 1, overflow = TextOverflow.Ellipsis, style = MaterialTheme.typography.bodySmall,
                modifier = Modifier.padding(start = Space.base))
        }
        if (open) {
            for (step in steps) {
                Row(Modifier.padding(start = Space.inner), verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Gap) {
                    Text(step.label(), style = MaterialTheme.typography.bodySmall, modifier = Modifier.weight(1f))
                    MetaText(step.status.replace('_', ' '))
                }
            }
        }
    }
}
