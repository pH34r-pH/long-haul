package org.longhaul.android.ui.main

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import org.longhaul.android.data.DeployPlan
import org.longhaul.android.data.DeployRun
import org.longhaul.android.data.TailnetPeer

@Composable
internal fun PeerCard(peer: TailnetPeer, deploy: DeployViewModel) {
    var open by rememberSaveable(peer.dnsName) { mutableStateOf(false) }
    val colors = MaterialTheme.colorScheme
    // A device already in the fleet only opens when the host can update or undo it.
    Card(onClick = { if (!peer.inFleet || peer.deployable) open = !open }, modifier = Modifier.fillMaxWidth(),
        colors = CardDefaults.cardColors(containerColor = colors.surfaceContainer)) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
            Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Gap) {
                StatusDot(dotColor(peer.online, colors.primary, colors.outline))
                Text(peer.name, fontWeight = FontWeight.SemiBold, modifier = Modifier.weight(1f))
                Text(if (peer.inFleet) "In fleet" else "Add to fleet", style = MaterialTheme.typography.labelLarge,
                    color = if (peer.inFleet) colors.onSurfaceVariant else colors.primary)
            }
            Text("${peer.os} · ${if (peer.online == true) "online" else "offline"}", style = MaterialTheme.typography.bodySmall,
                color = colors.onSurfaceVariant)
            if (open) {
                if (peer.deployable) DeployPanel(peer, deploy) else DryRun(peer)
            }
        }
    }
}

@Composable
private fun DryRun(peer: TailnetPeer) {
    Column(Modifier.padding(top = 8.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
        PlanText(peer.blockers, peer.steps)
        Note(when (peer.method) {
            "app" -> "Phones join through the app; nothing is installed remotely."
            "ssh" -> "Dry run only. This Fleet host doesn’t accept deploys from the app."
            else -> "Dry run only."
        })
    }
}

@Composable
private fun DeployPanel(peer: TailnetPeer, deploy: DeployViewModel) {
    val mine = deploy.target == peer.dnsName
    Column(Modifier.padding(top = 8.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
        if (mine) {
            deploy.error?.let { ErrorLine(it) }
            deploy.run?.let { RunSteps(it) }
        }
        val plan = deploy.plan.takeIf { mine }
        if (plan != null) {
            ReviewedPlan(plan, deploy)
        } else {
            OutlinedButton(onClick = { deploy.review(peer.dnsName) }, enabled = !deploy.busy,
                modifier = Modifier.fillMaxWidth().heightIn(min = 52.dp)) {
                Text(if (deploy.busy && mine) "Working…" else "Check access and review")
            }
            Note("The Fleet host uses its own SSH access. This phone holds none.")
        }
    }
}

@Composable
private fun ReviewedPlan(plan: DeployPlan, deploy: DeployViewModel) {
    var confirmUndo by remember(plan.hash) { mutableStateOf(false) }
    PlanText(plan.blockers, plan.steps)
    Button(onClick = { deploy.start("deploy") }, enabled = plan.canRun && !deploy.busy,
        modifier = Modifier.fillMaxWidth().heightIn(min = 52.dp)) {
        Text(if (plan.update) "Update this device" else "Add to fleet")
    }
    if (plan.canUndo) {
        TextButton(onClick = { if (confirmUndo) deploy.start("undo") else confirmUndo = true }, enabled = !deploy.busy) {
            Text(if (confirmUndo) "Tap again to remove it from the fleet" else "Undo deploy")
        }
    }
}

@Composable
private fun RunSteps(run: DeployRun) {
    for (step in run.steps) {
        Text("${if (step.ok) "✓" else "✕"} ${step.name}", style = MaterialTheme.typography.bodyMedium,
            color = if (step.ok) MaterialTheme.colorScheme.primary else MaterialTheme.colorScheme.error)
        Note(step.detail)
    }
    Note(when {
        run.running -> "Working on the Fleet host…"
        run.state != "done" -> "Stopped. Nothing further was run."
        run.kind == "undo" -> "Removed."
        else -> "Done. The device is in the fleet."
    })
}

@Composable
private fun PlanText(blockers: List<String>, steps: List<String>) {
    for (blocker in blockers) Text(blocker, style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.tertiary)
    steps.forEachIndexed { index, step -> Text("${index + 1}. $step", style = MaterialTheme.typography.bodySmall) }
}

@Composable
private fun Note(text: String) {
    Text(text, style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
}
