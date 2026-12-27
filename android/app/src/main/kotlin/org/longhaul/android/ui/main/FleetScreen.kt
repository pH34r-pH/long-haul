package org.longhaul.android.ui.main

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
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
import org.longhaul.android.data.Rating
import org.longhaul.android.data.SummaryLine
import org.longhaul.android.data.Vessel
import org.longhaul.android.data.VesselResource
import org.longhaul.android.data.summary
import org.longhaul.android.ui.theme.Space

@Composable
internal fun FleetScreen(fleet: FleetViewModel, flash: FlashViewModel, deploy: DeployViewModel) {
    val subtitle = if (fleet.editing) "Tailnet inventory"
        else "${fleet.vessels.size} ${if (fleet.vessels.size == 1) "vessel" else "vessels"} · updates every 10 s"
    Page("Fleet", subtitle) {
        if (fleet.editing) FleetAddress(fleet) else FleetList(fleet, flash, deploy)
    }
}

@Composable
private fun FleetAddress(fleet: FleetViewModel) {
    Column(verticalArrangement = Arrangement.spacedBy(Space.inner)) {
        Text("See the vessels on your tailnet and what they’re running.", color = MaterialTheme.colorScheme.onSurfaceVariant)
        OutlinedTextField(
            value = fleet.draft, onValueChange = { fleet.draft = it }, modifier = Modifier.fillMaxWidth(),
            label = { Text("Fleet address") }, placeholder = { Text("http://host.your-tailnet.ts.net:8787") },
            supportingText = { Text("Run `python -m long_haul.bridge.fleet` on a fleet host. Tailscale decides who can reach it.") },
            singleLine = true, keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Uri),
        )
        fleet.error?.let { ErrorLine(it) }
        PrimaryButton(onClick = fleet::save, enabled = fleet.draft.isNotBlank(), modifier = Modifier.fillMaxWidth()) {
            Text("Show fleet")
        }
    }
}

@Composable
private fun FleetList(fleet: FleetViewModel, flash: FlashViewModel, deploy: DeployViewModel) {
    Column(verticalArrangement = Arrangement.spacedBy(Space.inner)) {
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
        QuietButton(onClick = fleet::edit) { Text("Change Fleet address") }
    }
}

@Composable
private fun VesselCard(vessel: Vessel) {
    var open by rememberSaveable(vessel.id) { mutableStateOf(false) }
    val colors = MaterialTheme.colorScheme
    Panel(onClick = { open = !open }) {
        Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Gap) {
            StatusDot(dotColor(vessel.online, colors.primary, colors.outline))
            Text(vessel.name, style = MaterialTheme.typography.titleMedium, modifier = Modifier.weight(1f))
            MetaText(reach(vessel))
        }
        Summary(vessel)
        if (vessel.sessions.isNotEmpty()) SessionLine(vessel)
        if (open) ResourceList(vessel)
    }
}

@Composable
private fun Summary(vessel: Vessel) {
    val muted = MaterialTheme.colorScheme.onSurfaceVariant
    val lines = vessel.summary()
    if (lines.isEmpty()) Text("No hardware reported", style = MaterialTheme.typography.bodyMedium, color = muted)
    for (line in lines) LabelledLine(line, muted)
    if (lines.isEmpty()) return
    Rail(Modifier.padding(vertical = Space.tight))
    val rating = vessel.rating
    if (rating == null) LabelledLine(SummaryLine("AI", "Not rated"), muted)
    for (line in rating?.summary().orEmpty()) LabelledLine(line, MaterialTheme.colorScheme.primary)
}

@Composable
private fun LabelledLine(line: SummaryLine, label: Color) {
    Row {
        MetaText(line.label, Modifier.widthIn(min = Space.major).padding(end = Space.base).alignByBaseline(), label)
        Text(line.text, style = MaterialTheme.typography.bodyMedium, modifier = Modifier.weight(1f).alignByBaseline())
    }
}

@Composable
internal fun ResourceList(vessel: Vessel) {
    val muted = MaterialTheme.colorScheme.onSurfaceVariant
    Column(Modifier.padding(top = Space.base), verticalArrangement = Arrangement.spacedBy(Space.base)) {
        Rail()
        for (resource in vessel.resources) ResourceDetail(resource)
        Text(provenance(vessel.source), style = MaterialTheme.typography.bodySmall, color = muted)
        vessel.rating?.let { RatingNotes(it) }
    }
}

@Composable
private fun RatingNotes(rating: Rating) {
    val muted = MaterialTheme.colorScheme.onSurfaceVariant
    Column(verticalArrangement = Arrangement.spacedBy(Space.hair)) {
        MetaText("About the AI figures", color = MaterialTheme.colorScheme.primary)
        Text("Published peaks, not measured here. Rank is by total GPU FP32. LLM is memory speed, which largely sets " +
            "reply speed, and the model size that should fit at 4-bit.", style = MaterialTheme.typography.bodySmall, color = muted)
        for (note in rating.notes) Text(note, style = MaterialTheme.typography.bodySmall, color = muted)
    }
}

@Composable
private fun ResourceDetail(resource: VesselResource) {
    val muted = MaterialTheme.colorScheme.onSurfaceVariant
    Column(verticalArrangement = Arrangement.spacedBy(Space.hair)) {
        // Not a MetaText: uppercasing would turn "GiB" into "GIB".
        Text(listOfNotNull(resource.kind.uppercase(), resource.amount()).joinToString(" · "),
            style = MaterialTheme.typography.labelSmall, color = MaterialTheme.colorScheme.primary)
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
    PrimaryButton(onClick = flash::pair, enabled = !flash.busy && flash.code.isNotBlank(), modifier = Modifier.fillMaxWidth()) {
        Text(if (flash.busy) "Linking…" else "Link session")
    }
}
