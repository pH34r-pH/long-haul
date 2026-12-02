package org.longhaul.android.ui.main

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import org.longhaul.android.data.Field
import org.longhaul.android.data.Workflow

@Composable
internal fun WorkflowScreen(work: WorkViewModel) {
    val workflow = work.workflow ?: return
    Column(Modifier.fillMaxSize()) {
        TopBar(workflow.title, null, work::back)
        Column(Modifier.weight(1f).verticalScroll(rememberScrollState()).padding(horizontal = 16.dp, vertical = 8.dp),
            verticalArrangement = Arrangement.spacedBy(16.dp)) {
            for (field in workflow.fields) FormField(field, work.formValues[field.key].orEmpty()) { work.formValues[field.key] = it }
            Picker("Project", work.project?.title, work.projects, { it.title }, work::chooseProject)
            Picker("Run with", work.model?.name, work.models, { it.name }, work::chooseModel)
        }
        Column(Modifier.padding(16.dp), verticalArrangement = Gap) {
            work.error?.let { ErrorLine(it) }
            Button(onClick = work::submitWorkflow, enabled = !work.sending, modifier = Modifier.fillMaxWidth().heightIn(min = 52.dp)) {
                Text(if (work.sending) "Starting…" else workflow.action)
            }
            Text("Runs as a T3 thread with full access: the agent acts without asking. Follow it from Work.",
                style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
        }
    }
}

@Composable
private fun FormField(field: Field, value: String, onChange: (String) -> Unit) {
    OutlinedTextField(
        value = value, onValueChange = onChange, modifier = Modifier.fillMaxWidth(),
        label = { Text(field.label) }, placeholder = { Text(field.hint) },
        supportingText = if (field.required) null else ({ Text("Optional") }),
        singleLine = !field.multiline, minLines = if (field.multiline) 4 else 1, maxLines = if (field.multiline) 12 else 1,
        keyboardOptions = KeyboardOptions(keyboardType = if (field.key in uriFields) KeyboardType.Uri else KeyboardType.Text),
    )
}

private val uriFields = setOf("paper", "repo", "issue")

@Composable
internal fun SettingsScreen(work: WorkViewModel) {
    Column(Modifier.fillMaxSize()) {
        TopBar("Settings", null, work::back)
        Column(Modifier.verticalScroll(rememberScrollState()).padding(horizontal = 16.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
            SectionLabel("New work")
            Picker("Project", work.project?.title, work.projects, { it.title }, work::chooseProject)
            Picker("Run with", work.model?.name, work.models, { it.name }, work::chooseModel)
            Text("New threads run with full access, so the agent acts without asking you to approve each step. " +
                "Review the results and pull requests it opens.", style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.onSurfaceVariant)
            SectionLabel("Connection")
            SettingsCard("T3 host", work.endpoint) {
                TextButton(onClick = work::disconnect) { Text("Disconnect") }
            }
        }
    }
}

@Composable
private fun SettingsCard(title: String, detail: String, action: @Composable () -> Unit) {
    Card(Modifier.fillMaxWidth(), colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surfaceContainer)) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
            Text(title, fontWeight = FontWeight.SemiBold)
            Text(detail, style = MaterialTheme.typography.bodyMedium, color = MaterialTheme.colorScheme.onSurfaceVariant)
            action()
        }
    }
}

@Composable
internal fun ConnectScreen(work: WorkViewModel) {
    Column(Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(horizontal = 24.dp, vertical = 48.dp),
        verticalArrangement = Arrangement.spacedBy(16.dp)) {
        Text("Run your fleet from your phone", style = MaterialTheme.typography.headlineMedium, fontWeight = FontWeight.SemiBold)
        Text("Long Haul talks to the T3 Code host on your tailnet. Tailscale decides who can reach it; T3 approves this phone.",
            color = MaterialTheme.colorScheme.onSurfaceVariant)
        OutlinedTextField(
            value = work.endpoint, onValueChange = { work.endpoint = it }, enabled = work.connection == Connection.Offline,
            modifier = Modifier.fillMaxWidth(), label = { Text("T3 MCP URL") }, placeholder = { Text("https://host.example.ts.net/mcp") },
            supportingText = { Text("In T3 Code, open the environment menu and choose Copy MCP URL.") },
            singleLine = true, keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Uri),
        )
        work.error?.let { ErrorLine(it) }
        ConnectActions(work)
    }
}

@Composable
private fun ConnectActions(work: WorkViewModel) {
    when (work.connection) {
        Connection.Authorizing, Connection.Restoring -> {
            Text(if (work.connection == Connection.Restoring) "Reconnecting to T3…" else "Approve in your browser, then return here. Waiting up to 10 minutes…")
            OutlinedButton(onClick = work::cancelConnect) { Text("Cancel") }
        }
        else -> Button(onClick = work::connect, enabled = work.endpoint.isNotBlank(),
            modifier = Modifier.fillMaxWidth().heightIn(min = 52.dp)) { Text("Approve in T3") }
    }
}
