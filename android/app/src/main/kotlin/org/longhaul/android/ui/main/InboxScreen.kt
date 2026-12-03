package org.longhaul.android.ui.main

import android.text.format.DateUtils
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
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.AssistChip
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import java.time.Instant
import org.longhaul.android.data.ThreadSummary
import org.longhaul.android.data.Workflow
import org.longhaul.android.ui.theme.LhIcons

@Composable
internal fun InboxScreen(work: WorkViewModel) {
    Column(Modifier.fillMaxSize()) {
        InboxHeader(work)
        LazyColumn(Modifier.weight(1f).fillMaxWidth().padding(horizontal = 16.dp)) {
            work.syncError?.let { item("sync") { ErrorLine(it) } }
            inboxSections(work)
        }
        work.error?.let { Box(Modifier.padding(horizontal = 16.dp)) { ErrorLine(it) } }
        WorkflowChips(enabled = !work.sending, start = work::startWorkflow)
        Composer(work.prompt, { work.prompt = it }, "Ask the fleet…", work.sending, work::ask) {
            RunControls(work.models, work.newRun, !work.sending, work::chooseNewRun)
        }
    }
}

private fun LazyListScope.inboxSections(work: WorkViewModel) {
    val inbox = work.inbox
    val project = { thread: ThreadSummary -> work.projectName(thread.projectId) }
    if (inbox.needsYou.isNotEmpty()) {
        item("needs") { SectionLabel("Needs you · ${inbox.needsYou.size}", MaterialTheme.colorScheme.tertiary) }
        items(inbox.needsYou, key = { "n-" + it.id }) { ThreadCard(it, project(it), attention = true) { work.openThread(it) } }
    }
    if (inbox.running.isNotEmpty()) {
        item("running") { SectionLabel("Running · ${inbox.running.size}") }
        items(inbox.running, key = { "r-" + it.id }) { ThreadCard(it, project(it), attention = false) { work.openThread(it) } }
    }
    if (inbox.recent.isNotEmpty()) {
        item("recent") { SectionLabel("Recent") }
        items(inbox.recent, key = { "c-" + it.id }) { RecentRow(it, project(it)) { work.openThread(it) } }
    }
    if (inbox.isEmpty) item("empty") { EmptyInbox(work.inboxLoaded) }
}

@Composable
private fun InboxHeader(work: WorkViewModel) {
    Row(Modifier.fillMaxWidth().padding(start = 20.dp, end = 8.dp, top = 12.dp), verticalAlignment = Alignment.CenterVertically) {
        Text("Work", style = MaterialTheme.typography.headlineMedium, fontWeight = FontWeight.SemiBold, modifier = Modifier.weight(1f))
        ProjectPill(work)
        IconButton(onClick = work::openSettings) { Icon(LhIcons.Settings, contentDescription = "Settings") }
    }
}

/** Chooses where new work from this screen runs. */
@Composable
private fun ProjectPill(work: WorkViewModel) {
    var open by remember { mutableStateOf(false) }
    Box {
        OutlinedButton(onClick = { open = true }, enabled = work.projects.isNotEmpty(), modifier = Modifier.heightIn(min = 40.dp)) {
            StatusDot(MaterialTheme.colorScheme.primary)
            Text(work.project?.title ?: "Choose project", maxLines = 1, overflow = TextOverflow.Ellipsis,
                modifier = Modifier.padding(horizontal = 6.dp))
            Icon(LhIcons.Down, contentDescription = null, modifier = Modifier.size(16.dp))
        }
        DropdownMenu(expanded = open, onDismissRequest = { open = false }) {
            for (option in work.projects) {
                DropdownMenuItem(text = { Text(option.title) }, onClick = { open = false; work.chooseProject(option) })
            }
        }
    }
}

@Composable
private fun ThreadCard(thread: ThreadSummary, project: String?, attention: Boolean, open: () -> Unit) {
    val colors = MaterialTheme.colorScheme
    Card(onClick = open, shape = RoundedCornerShape(16.dp), modifier = Modifier.fillMaxWidth().padding(bottom = 8.dp),
        colors = CardDefaults.cardColors(containerColor = if (attention) colors.tertiaryContainer else colors.surfaceContainer)) {
        Column(Modifier.padding(horizontal = 16.dp, vertical = 14.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
            Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Gap) {
                Text(thread.title, fontWeight = FontWeight.SemiBold, maxLines = 2, overflow = TextOverflow.Ellipsis, modifier = Modifier.weight(1f))
                if (!attention) StatusDot(colors.primary)
            }
            Text(cardLine(thread, project), style = MaterialTheme.typography.bodyMedium,
                color = if (attention) colors.onTertiaryContainer else colors.onSurfaceVariant)
        }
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
private fun RecentRow(thread: ThreadSummary, project: String?, open: () -> Unit) {
    Column(Modifier.fillMaxWidth().clickable(onClick = open)) {
        Row(Modifier.padding(horizontal = 4.dp, vertical = 12.dp), verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Gap) {
            Column(Modifier.weight(1f)) {
                Text(thread.title, maxLines = 1, overflow = TextOverflow.Ellipsis)
                Text(listOfNotNull(project, prSummary(thread)).joinToString(" · ").ifEmpty { status(thread.status) },
                    style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
            }
            Text(ago(thread.updatedAt) ?: status(thread.status), style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.onSurfaceVariant)
        }
        HorizontalDivider(color = MaterialTheme.colorScheme.outlineVariant)
    }
}

private fun status(value: String) = value.replace('_', ' ')

private fun ago(timestamp: String?): String? = runCatching {
    DateUtils.getRelativeTimeSpanString(Instant.parse(timestamp).toEpochMilli(), System.currentTimeMillis(),
        DateUtils.MINUTE_IN_MILLIS, DateUtils.FORMAT_ABBREV_RELATIVE).toString()
}.getOrNull()

@Composable
private fun EmptyInbox(loaded: Boolean) {
    Column(Modifier.fillMaxWidth().padding(vertical = 48.dp), horizontalAlignment = Alignment.CenterHorizontally, verticalArrangement = Gap) {
        Text(if (loaded) "Nothing in flight" else "Loading your work…", style = MaterialTheme.typography.titleMedium)
        if (loaded) {
            Text("Start one of the workflows below, or just ask.", color = MaterialTheme.colorScheme.onSurfaceVariant)
        }
    }
}

@Composable
private fun WorkflowChips(enabled: Boolean, start: (Workflow) -> Unit) {
    Row(Modifier.fillMaxWidth().horizontalScroll(rememberScrollState()).padding(horizontal = 16.dp), horizontalArrangement = Gap) {
        for (workflow in Workflow.entries) {
            AssistChip(onClick = { start(workflow) }, enabled = enabled, label = { Text(workflow.chip) })
        }
    }
}
