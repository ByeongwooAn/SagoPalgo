package com.sagopalgo.api.papertrading.controller;

import static org.assertj.core.api.Assertions.assertThat;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.sagopalgo.api.config.PersonalModeProperties;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Clock;
import java.time.Instant;
import java.time.ZoneOffset;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

class AutomatedPaperTradingControllerTest {

    private static final String RUN = "2026-11-27-000660";
    private static final String APPLE = "2026-11-30-aapl";
    private static final Clock CLOCK = Clock.fixed(Instant.parse("2026-11-27T09:00:30Z"), ZoneOffset.UTC);

    @TempDir Path directory;

    @Test
    void servesFreshSnapshotAndRetainsStaleLedgerForDisplay() throws Exception {
        var controller = controller(true, RUN);
        writeSnapshot("2026-11-27T18:00:00+09:00");
        var response = controller.getDashboard(null);
        assertThat(response.getHeaders().getCacheControl()).isEqualTo("no-store");
        assertThat(response.getBody().data().available()).isTrue();
        assertThat(response.getBody().data().online()).isTrue();
        assertThat(response.getBody().data().snapshot().path("runId").asText()).isEqualTo(RUN);

        writeSnapshot("2026-11-27T17:50:00+09:00");
        var stale = controller.getDashboard(null).getBody().data();
        assertThat(stale.available()).isTrue();
        assertThat(stale.online()).isFalse();
    }

    @Test
    void unavailableWhenMissingInvalidOrOutsidePersonalMode() throws Exception {
        assertThat(controller(true, RUN).getDashboard(null).getBody().data().available()).isFalse();
        writeSnapshot("not-a-time");
        assertThat(controller(true, RUN).getDashboard(null).getBody().data().available()).isFalse();
        writeSnapshot("2026-11-27T18:00:00+09:00");
        assertThat(controller(false, RUN).getDashboard(null).getBody().data().available()).isFalse();
        assertThat(controller(true, "../" + RUN).getDashboard(null).getBody().data().available()).isFalse();
    }

    @Test
    void selectsOnlyConfiguredTrialsAndKeepsTheOriginalDefault() throws Exception {
        writeSnapshot("2026-11-27T18:00:00+09:00");
        writeSnapshot(APPLE, "2026-11-27T18:00:00+09:00", "NASDAQ");
        var personal = new PersonalModeProperties(true, 1L, "local", "local@example.com");
        var controller = new AutomatedPaperTradingController(new ObjectMapper(), personal,
            directory.toString(), RUN, APPLE, CLOCK);
        var response = controller.getDashboard(null).getBody().data();
        assertThat(response.snapshot().path("runId").asText()).isEqualTo(RUN);
        assertThat(response.runs()).extracting(AutomatedPaperTradingController.RunOption::runId)
            .containsExactly(RUN, APPLE);
        var selected = controller.getDashboard(APPLE).getBody().data();
        assertThat(selected.snapshot().path("runId").asText()).isEqualTo(APPLE);
        assertThat(selected.runs().get(1).market()).isEqualTo("NASDAQ");
        assertThat(controller.getDashboard("../" + APPLE).getBody().data().available()).isFalse();
    }

    private AutomatedPaperTradingController controller(boolean enabled, String run) {
        var personal = new PersonalModeProperties(enabled, 1L, "local", "local@example.com");
        return new AutomatedPaperTradingController(new ObjectMapper(), personal, directory.toString(), run, "", CLOCK);
    }

    private void writeSnapshot(String publishedAt) throws Exception {
        writeSnapshot(RUN, publishedAt, "KRX");
    }

    private void writeSnapshot(String run, String publishedAt, String market) throws Exception {
        Path runDirectory = Files.createDirectories(directory.resolve(run));
        Files.writeString(runDirectory.resolve("dashboard.json"), """
            {"schemaVersion":1,"runId":"%s","publishedAt":"%s","market":"%s",
             "entry":{},"portfolio":{},"fills":[],"closedDays":[]}
            """.formatted(run, publishedAt, market));
    }
}
