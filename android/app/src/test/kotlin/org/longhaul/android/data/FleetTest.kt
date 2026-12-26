package org.longhaul.android.data

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Test

class FleetTest {
    private val payload = """{"schemaVersion":1,"vessels":[{"id":"desk","name":"Desk","class":"station","source":"discovered",
        "online":true,"path":"local","resources":[{"kind":"cpu","model":"Ryzen","memoryMiB":null,"computeTops":null},
        {"kind":"gpu","model":"GTX","memoryMiB":8192.0,"computeTops":null},{"kind":"gpu","model":"GTX","memoryMiB":8192.0,"computeTops":null},
        {"kind":"memory","model":"RAM","memoryMiB":24576.0,"computeTops":null}]},
        {"id":"p","name":"Pixel","class":"light_craft","source":"manifest","online":null,"path":null,"resources":[]}]}"""

    @Test fun parsesUnknownsAsNullAndSummarisesHardware() {
        val vessels = parseFleet(JSONObject(payload))
        assertEquals(listOf("CPU Ryzen", "GPU 2× GTX (8 GiB)", "NPU Not checked", "RAM 24 GiB"),
            vessels[0].summary().map { "${it.label} ${it.text}" })
        assertNull(vessels[1].online)
        assertEquals(emptyList<SummaryLine>(), vessels[1].summary())
    }

    @Test fun saysWhetherAnNpuWasFoundAbsentOrOnlyListed() {
        fun npu(extra: String, resources: String) = parseFleet(JSONObject(
            """{"schemaVersion":1,"vessels":[{"id":"v"$extra,"resources":[$resources]}]}""",
        )).single().summary().single { it.label == "NPU" }.text
        val cpu = """{"kind":"cpu","model":"AMD Ryzen 9 7900X 12-Core Processor"}"""
        assertEquals("None found", npu(""","npuProbe":"none"""", cpu))
        assertEquals("Check failed", npu(""","npuProbe":"failed"""", cpu))
        assertEquals("Qualcomm Hexagon NPU (SM8850) · per chip spec",
            npu("", """{"kind":"npu","model":"Qualcomm Hexagon NPU (SM8850)","basis":"specification"}"""))
        assertEquals("Ryzen 9 7900X", shortName("AMD Ryzen 9 7900X 12-Core Processor"))
        assertEquals("Radeon Graphics", shortName("AMD Radeon(TM) Graphics"))
    }

    @Test fun readsTheHostsRatingAndShowsTheRank() {
        val vessel = parseFleet(JSONObject("""{"schemaVersion":1,"vessels":[{"id":"v","rating":{"generation":"Pascal · 2016",
            "compute":"2× 6.5 TFLOPS FP32","llm":"256 GB/s","rank":1,"ranked":3,"notes":["n"]}},{"id":"w","rating":null}]}"""))
        assertEquals(listOf("GEN Pascal · 2016", "AI #1 of 3 · 2× 6.5 TFLOPS FP32", "LLM 256 GB/s"),
            vessel[0].rating?.summary()?.map { "${it.label} ${it.text}" })
        assertNull(vessel[1].rating)
    }

    @Test fun namesAnNpuOnlyForKnownChipFamilies() {
        assertEquals("Qualcomm Hexagon NPU (SM8850)", npuFromSpec("QTI", "SM8850"))
        assertEquals("Google Tensor TPU (Tensor G3)", npuFromSpec("Google", "Tensor G3"))
        assertNull(npuFromSpec("Qualcomm", "SM7250"))
        assertNull(npuFromSpec("Mediatek", "MT6989"))
        assertNull(npuFromSpec(null, null))
    }

    @Test fun peersAreDeployableOnlyWhenTheHostAcceptsItAndTheMethodIsSsh() {
        fun peers(deploy: Boolean) = parsePeers(JSONObject("""{"deploy":$deploy,"peers":[
            {"name":"box","dnsName":"box.ts.net","os":"linux","online":true,"inFleet":false,"plan":{"method":"ssh"}},
            {"name":"pc","dnsName":"pc.ts.net","os":"windows","online":true,"inFleet":false,"plan":{"method":"local"}}]}"""))
        assertEquals(listOf(true, false), peers(true).map { it.deployable })
        assertEquals(listOf(false, false), peers(false).map { it.deployable })
    }

    @Test fun parsesAPlanAndARun() {
        val plan = parsePlan(JSONObject("""{"hash":"abc","steps":["one"],"blockers":["offline"],"update":true,"canUndo":true}"""))
        assertEquals(false, plan.canRun)
        val run = parseRun(JSONObject("""{"state":"running","kind":"undo","steps":[{"name":"Connect","ok":true,"detail":"d"}]}"""))
        assertEquals(true, run.running)
        assertEquals("Connect", run.steps.single().name)
    }

    @Test fun httpsOnTheFleetPortIsReadAsHttp() {
        for (typed in listOf("https://box.tail1.ts.net:8787", " HTTPS://box.tail1.ts.net:8787/ ")) {
            assertEquals("http://box.tail1.ts.net:8787/v1/fleet", fleetEndpoint(typed).toString())
        }
        for (kept in listOf("https://box.tail1.ts.net", "https://box.tail1.ts.net:8443", "https://example.com:8787")) {
            assertEquals("$kept/v1/fleet", fleetEndpoint(kept).toString())
        }
    }

    @Test fun rejectsUnknownSchema() {
        assertThrows(IllegalArgumentException::class.java) { parseFleet(JSONObject("""{"schemaVersion":2,"vessels":[]}""")) }
    }

    @Test fun endpointAllowsOnlyTailnetOrHttps() {
        assertEquals("http://box.tail1.ts.net:8787/v1/fleet", fleetEndpoint("http://box.tail1.ts.net:8787").toString())
        assertEquals("https://example.com/v1/fleet", fleetEndpoint("https://example.com/").toString())
        for (bad in listOf("http://example.com", "http://100.1.2.3:8787", "http://127.0.0.1:8787", "ftp://a.ts.net", "http://a.ts.net/x", "")) {
            assertThrows(bad, IllegalArgumentException::class.java) { fleetEndpoint(bad) }
        }
        assertEquals("http://127.0.0.1:8787/v1/fleet", fleetEndpoint("http://127.0.0.1:8787", allowLoopback = true).toString())
    }

    @Test fun parsesVerifiedSessionEvidence() {
        val vessels = parseFleet(JSONObject("""{"schemaVersion":1,"vessels":[{"id":"p","name":"Pixel","class":"light_craft","source":"enrolled",
            "online":null,"path":null,"resources":[],"priorSessions":[{"source":"browser","acceptedAt":1.5,"tier":"F0"},
            {"source":"app","acceptedAt":2.5,"tier":"F0"}]}]}"""))
        assertEquals(listOf("browser", "app"), vessels[0].sessions.map { it.source })
        assertEquals(emptyList<SessionEvidence>(), parseFleet(JSONObject(payload))[0].sessions)
    }

    @Test fun parsesTailnetPeersWithTheirPlans() {
        val peers = parsePeers(JSONObject("""{"peers":[{"name":"kestrel","os":"linux","online":true,"inFleet":false,
            "plan":{"method":"tailscale-ssh","blockers":["Tailscale SSH is off"],"steps":["a","b"]}},
            {"name":"Pixel","os":"android","online":null,"inFleet":true}]}"""))
        assertEquals(listOf("Tailscale SSH is off"), peers[0].blockers)
        assertEquals(2, peers[0].steps.size)
        assertNull(peers[1].online)
        assertEquals(emptyList<String>(), peers[1].steps)
    }
}
