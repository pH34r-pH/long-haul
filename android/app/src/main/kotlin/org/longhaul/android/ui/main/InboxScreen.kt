package org.longhaul.android.ui.main

import android.text.format.DateUtils
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyListScope
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.material3.AssistChip
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.semantics.selected
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import java.time.Instant
import org.longhaul.android.data.ThreadSummary
import org.longhaul.android.data.Workflow
import org.longhaul.android.ui.theme.LhIcons
import org.longhaul.android.ui.theme.Sharp
import org.longhaul.android.ui.theme.Size
import org.longhaul.android.ui.theme.Space

/** Compact: the thread list with the new-work composer under it. */
@Composable
internal fun InboxScreen(work: WorkViewModel) {
    Column(Modifier.fillMaxSize()) {
        Box(Modifier.weight(1f)) { InboxList(work) }
        Rail()
        NewWorkInput(work)
    }
}

/** The thread list by itself; beside a detail pane it marks the open thread. */
@Composable
internal fun InboxList(work: WorkViewModel) {
    Column(Modifier.fillMaxSize()) {
        InboxHeader(work)
        Rail()
        LazyColumn(Modifier.weight(1f).fillMaxWidth().padding(horizontal = Space.block)) {
            // An open thread shows this itself.
            if (work.route != Route.Thread) work.syncError?.let { item("sync") { ErrorLine(it) } }
            inboxSections(work)
        }
    }
}

/** The detail pane when no thread is open. */
@Composable
internal fun NewWorkScreen(work: WorkViewModel) {
    Column(Modifier.fillMaxSize()) {
        Column(Modifier.weight(1f).fillMaxWidth().padding(Space.section), verticalArrangement = Arrangement.spacedBy(Space.base, Alignment.CenterVertically),
            horizontalAlignment = Alignment.CenterHorizontally) {
            MetaText("No thread open")
            Text("Choose a thread, or start new work below.", style = MaterialTheme.typography.titleMedium, textAlign = TextAlign.Center)
        }
        Rail()
        NewWorkInput(work)
    }
}

@Composable
private fun NewWorkInput(work: WorkViewModel) {
    Column {
        work.error?.let { Box(Modifier.padding(horizontal = Space.block)) { ErrorLine(it) } }
        WorkflowChips(enabled = !work.sending, start = work::startWorkflow)
        Composer(work.prompt, { work.prompt = it }, "Ask the fleet…", work.sending, work::ask) {
            RunControls(work.models, work.newRun, !work.sending, work::chooseNewRun)
        }
    }
}

private fun LazyListScope.inboxSections(work: WorkViewModel) {
    val inbox = work.inbox
    val project = { thread: ThreadSummary -> work.projectName(thread.projectId) }
    val isOpen = { thread: ThreadSummary -> work.thread?.id == thread.id }
    if (inbox.needsYou.isNotEmpty()) {
        item("needs") { SectionLabel("Needs you · ${inbox.needsYou.size}", MaterialTheme.colorScheme.tertiary) }
        items(inbox.needsYou, key = { "n-" + it.id }) { ThreadCard(it, project(it), attention = true, isOpen(it)) { work.openThread(it) } }
    }
    if (inbox.running.isNotEmpty()) {
        item("running") { SectionLabel("Running · ${inbox.running.size}") }
        items(inbox.running, key = { "r-" + it.id }) { ThreadCard(it, project(it), attention = false, isOpen(it)) { work.openThread(it) } }
    }
    if (inbox.recent.isNotEmpty()) {
        item("recent") { SectionLabel("Recent") }
        items(inbox.recent, key = { "c-" + it.id }) { RecentRow(it, project(it), isOpen(it)) { work.openThread(it) } }
    }
    if (inbox.isEmpty) item("empty") { EmptyInbox(work.inboxLoaded) }
}

@Composable
private fun InboxHeader(work: WorkViewModel) {
    Row(Modifier.fillMaxWidth().padding(start = Space.block, end = Space.tight, top = Space.base, bottom = Space.base),
        verticalAlignment = Alignment.CenterVertically) {
        Text("Work", style = MaterialTheme.typography.headlineMedium, modifier = Modifier.weight(1f))
        ProjectPill(work)
        IconButton(onClick = work::openSettings, modifier = Modifier.size(Size.touch)) { Icon(LhIcons.Settings, contentDescription = "Settings") }
    }
}

/** Chooses where new work from this screen runs. */
@Composable
private fun ProjectPill(work: WorkViewModel) {
    var open by remember { mutableStateOf(false) }
    Box {
        SecondaryButton(onClick = { open = true }, enabled = work.projects.isNotEmpty()) {
            StatusDot(MaterialTheme.colorScheme.primary)
            Text(work.project?.title ?: "Choose project", maxLines = 1, overflow = TextOverflow.Ellipsis,
                modifier = Modifier.weight(1f, fill = false).padding(horizontal = Space.base))
            Icon(LhIcons.Down, contentDescription = null, modifier = Modifier.size(Size.icon))
        }
        DropdownMenu(expanded = open, onDismissRequest = { open = false }) {
            for (option in work.projects) {
                DropdownMenuItem(text = { Text(option.title) }, onClick = { open = false; work.chooseProject(option) })
            }
        }
    }
}

@Composable
private fun ThreadCard(thread: ThreadSummary, project: String?, attention: Boolean, selected: Boolean, open: () -> Unit) {
    val colors = MaterialTheme.colorScheme
    Panel(
        Modifier.padding(bottom = Space.base).semantics { this.selected = selected }, onClick = open,
        color = when { attention -> colors.tertiaryContainer; selected -> colors.primaryContainer; else -> colors.surfaceContainer },
        edge = when { selected -> colors.primary; attention -> colors.tertiary; else -> colors.outlineVariant },
    ) {
        Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Gap) {
            Text(thread.title, style = MaterialTheme.typography.titleMedium, maxLines = 2, overflow = TextOverflow.Ellipsis, modifier = Modifier.weight(1f))
            if (!attention) StatusDot(colors.primary)
        }
        Text(cardLine(thread, project), style = MaterialTheme.typography.bodyMedium,
            color = if (attention) colors.onTertiaryContainer else colors.onSurfaceVariant)
    }
}

private fun cardLine(thread: ThreadSummary, project: String?): String {
    val state = when (thread.status) {
        "waiting" -> "Waiting for your reply"
        "failed" -> "Failed — open to see what happened"
        "interrupted" -> "Interrupted — open to continue"
        else -> "Running"
    }
    return listOfNotNull(state, project, prSummary(thread)).joinToString(" · ")
}

private fun prSummary(thread: ThreadSummary): String? = when (thread.openPullRequests) {
    0 -> null
    1 -> "1 open PR"
    else -> "${thread.openPullRequests} open PRs"
}

@Composable
private fun RecentRow(thread: ThreadSummary, project: String?, selected: Boolean, open: () -> Unit) {
    Column(Modifier.fillMaxWidth().background(if (selected) MaterialTheme.colorScheme.primaryContainer else Color.Transparent, Sharp)
        .clickable(onClick = open).semantics { this.selected = selected }) {
        Row(Modifier.heightIn(min = Size.touch).padding(horizontal = Space.tight, vertical = Space.inner),
            verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Gap) {
            Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(Space.hair)) {
                Text(thread.title, style = MaterialTheme.typography.bodyLarge, maxLines = 1, overflow = TextOverflow.Ellipsis)
                Text(listOfNotNull(project, prSummary(thread)).joinToString(" · ").ifEmpty { status(thread.status) },
                    style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
            }
            MetaText(ago(thread.updatedAt) ?: status(thread.status))
        }
        Rail()
    }
}

private fun status(value: String) = value.replace('_', ' ')

private fun ago(timestamp: String?): String? = runCatching {
    DateUtils.getRelativeTimeSpanString(Instant.parse(timestamp).toEpochMilli(), System.currentTimeMillis(),
        DateUtils.MINUTE_IN_MILLIS, DateUtils.FORMAT_ABBREV_RELATIVE).toString()
}.getOrNull()

@Composable
private fun EmptyInbox(loaded: Boolean) {
    Column(Modifier.fillMaxWidth().padding(vertical = Space.major), horizontalAlignment = Alignment.CenterHorizontally, verticalArrangement = Gap) {
        Text(if (loaded) "Nothing in flight" else "Loading your work…", style = MaterialTheme.typography.titleMedium)
        if (loaded) {
            Text("Start one of the workflows, or just ask.", color = MaterialTheme.colorScheme.onSurfaceVariant)
        }
    }
}

@Composable
private fun WorkflowChips(enabled: Boolean, start: (Workflow) -> Unit) {
    Row(Modifier.fillMaxWidth().horizontalScroll(rememberScrollState()).padding(horizontal = Space.block), horizontalArrangement = Gap) {
        for (workflow in Workflow.entries) {
            AssistChip(onClick = { start(workflow) }, enabled = enabled, label = { Text(workflow.chip) }, shape = Sharp)
        }
    }
}
