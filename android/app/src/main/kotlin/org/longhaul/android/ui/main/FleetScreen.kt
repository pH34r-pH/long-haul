package org.longhaul.android.ui.main

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardCapitalization
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import org.longhaul.android.data.Rating
import org.longhaul.android.data.SummaryLine
import org.longhaul.android.data.Vessel
import org.longhaul.android.data.VesselResource
import org.longhaul.android.data.summary

@Composable
internal fun FleetScreen(fleet: FleetViewModel, flash: FlashViewModel, deploy: DeployViewModel) {
    val subtitle = if (fleet.editing) "Vessels on your tailnet and what they’re running"
        else "${fleet.vessels.size} ${if (fleet.vessels.size == 1) "vessel" else "vessels"} · updates every 10 s"
    Page("Fleet", subtitle) {
        if (fleet.editing) FleetAddress(fleet) else FleetList(fleet, flash, deploy)
    }
}

@Composable
private fun FleetAddress(fleet: FleetViewModel) {
    Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
        OutlinedTextField(
            value = fleet.draft, onValueChange = { fleet.draft = it }, modifier = Modifier.fillMaxWidth(),
            label = { Text("Fleet address") }, placeholder = { Text("http://host.your-tailnet.ts.net:8787") },
            supportingText = { Text("Run `python -m long_haul.bridge.fleet` on a fleet host. Tailscale decides who can reach it.") },
            singleLine = true, keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Uri),
        )
        fleet.error?.let { ErrorLine(it) }
        Button(onClick = fleet::save, enabled = fleet.draft.isNotBlank(), modifier = Modifier.fillMaxWidth().heightIn(min = 52.dp)) {
            Text("Show fleet")
        }
    }
}

@Composable
private fun FleetList(fleet: FleetViewModel, flash: FlashViewModel, deploy: DeployViewModel) {
    Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
        fleet.error?.let { ErrorLine(it) }
        if (fleet.vessels.isEmpty()) {
            InfoCard(if (fleet.loaded) "No vessels reported" else "Loading the fleet…",
                if (fleet.loaded) "The inventory service is running but knows of no vessels yet." else fleet.url)
        }
        for (vessel in fleet.vessels) VesselCard(vessel)
        PairCard(flash)
        if (fleet.peers.isNotEmpty()) {
            SectionLabel("Other devices on your tailnet")
            for (peer in fleet.peers) PeerCard(peer, deploy)
        }
        TextButton(onClick = fleet::edit) { Text("Change Fleet address") }
    }
}

@Composable
private fun VesselCard(vessel: Vessel) {
    var open by rememberSaveable(vessel.id) { mutableStateOf(false) }
    val colors = MaterialTheme.colorScheme
    Card(onClick = { open = !open }, modifier = Modifier.fillMaxWidth(),
        colors = CardDefaults.cardColors(containerColor = colors.surfaceContainer)) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
            Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Gap) {
                StatusDot(dotColor(vessel.online, colors.primary, colors.outline))
                Text(vessel.name, fontWeight = FontWeight.SemiBold, modifier = Modifier.weight(1f))
                Text(reach(vessel), style = MaterialTheme.typography.bodySmall, color = colors.onSurfaceVariant)
            }
            Summary(vessel)
            if (vessel.sessions.isNotEmpty()) SessionLine(vessel)
            if (open) ResourceList(vessel)
        }
    }
}

@Composable
private fun Summary(vessel: Vessel) {
    val muted = MaterialTheme.colorScheme.onSurfaceVariant
    val lines = vessel.summary()
    if (lines.isEmpty()) Text("No hardware reported", style = MaterialTheme.typography.bodyMedium, color = muted)
    for (line in lines) LabelledLine(line, muted)
    if (lines.isEmpty()) return
    HorizontalDivider(Modifier.padding(vertical = 4.dp), color = MaterialTheme.colorScheme.outlineVariant)
    val rating = vessel.rating
    if (rating == null) LabelledLine(SummaryLine("AI", "Not rated"), muted)
    for (line in rating?.summary().orEmpty()) LabelledLine(line, MaterialTheme.colorScheme.primary)
}

@Composable
private fun LabelledLine(line: SummaryLine, label: Color) {
    Row {
        Text(line.label, style = MaterialTheme.typography.labelMedium, color = label, modifier = Modifier.width(40.dp))
        Text(line.text, style = MaterialTheme.typography.bodyMedium, modifier = Modifier.weight(1f))
    }
}

@Composable
internal fun ResourceList(vessel: Vessel) {
    val muted = MaterialTheme.colorScheme.onSurfaceVariant
    Column(Modifier.padding(top = 8.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
        HorizontalDivider(color = MaterialTheme.colorScheme.outlineVariant)
        for (resource in vessel.resources) ResourceDetail(resource)
        Text(provenance(vessel.source), style = MaterialTheme.typography.bodySmall, color = muted)
        vessel.rating?.let { RatingNotes(it) }
    }
}

@Composable
private fun RatingNotes(rating: Rating) {
    val muted = MaterialTheme.colorScheme.onSurfaceVariant
    Column {
        Text("About the AI figures", style = MaterialTheme.typography.labelMedium, color = MaterialTheme.colorScheme.primary)
        Text("Published peaks, not measured here. Rank is by total GPU FP32. LLM is memory speed, which largely sets " +
            "reply speed, and the model size that should fit at 4-bit.", style = MaterialTheme.typography.bodySmall, color = muted)
        for (note in rating.notes) Text(note, style = MaterialTheme.typography.bodySmall, color = muted)
    }
}

@Composable
private fun ResourceDetail(resource: VesselResource) {
    val muted = MaterialTheme.colorScheme.onSurfaceVariant
    Column {
        Text(listOfNotNull(resource.kind.uppercase(), resource.amount()).joinToString(" · "),
            style = MaterialTheme.typography.labelMedium, fontWeight = FontWeight.Medium, color = MaterialTheme.colorScheme.primary)
        Text(resource.model ?: "Unidentified", style = MaterialTheme.typography.bodyMedium)
        for (line in resource.details) Text(line, style = MaterialTheme.typography.bodySmall, color = muted)
        if (resource.fromSpec) Text("Listed from the chip’s published design; not probed.", style = MaterialTheme.typography.bodySmall, color = muted)
    }
}

private fun provenance(source: String) = when (source) {
    "discovered", "remote" -> "Read from the device itself."
    "enrolled" -> "Reported by the device when it enrolled."
    "phone" -> "Read from this phone."
    else -> "From a vessel manifest; not a live measurement."
}

internal fun dotColor(online: Boolean?, on: Color, other: Color) = if (online == true) on else other

private fun reach(vessel: Vessel): String = when {
    vessel.path == "local" -> "This host"
    vessel.online == true -> if (vessel.path == "relay") "Online · relayed" else "Online · direct"
    vessel.online == false -> "Offline"
    else -> "Unknown"
}

@Composable
private fun SessionLine(vessel: Vessel) {
    val browser = vessel.sessions.count { it.source == "browser" }
    val app = vessel.sessions.count { it.source == "app" }
    val parts = listOfNotNull(
        if (browser > 0) "$browser from the browser" else null,
        if (app > 0) "$app from this app" else null,
    )
    Text("Verified sessions: ${parts.joinToString(" · ")}", style = MaterialTheme.typography.bodySmall,
        color = MaterialTheme.colorScheme.primary, fontWeight = FontWeight.Medium)
}

@Composable
private fun PairCard(flash: FlashViewModel) {
    InfoCard("Link a browser session",
        "On flash.tyharbin.com, contribute a toy job and choose Remember this session. Enter the code here to show that session on this phone.")
    OutlinedTextField(
        value = flash.code, onValueChange = { flash.code = it.uppercase().take(12) }, modifier = Modifier.fillMaxWidth(),
        label = { Text("Pairing code") }, singleLine = true,
        keyboardOptions = KeyboardOptions(capitalization = KeyboardCapitalization.Characters),
    )
    flash.pairMessage?.let { Text(it, style = MaterialTheme.typography.bodyMedium, color = MaterialTheme.colorScheme.onSurfaceVariant) }
    Button(onClick = flash::pair, enabled = !flash.busy && flash.code.isNotBlank(), modifier = Modifier.fillMaxWidth().heightIn(min = 52.dp)) {
        Text(if (flash.busy) "Linking…" else "Link session")
    }
}
