package com.sagopalgo.api.papertrading.controller;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.header;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.sagopalgo.api.common.exception.ApiException;
import com.sagopalgo.api.common.exception.ErrorCode;
import com.sagopalgo.api.config.PersonalModeProperties;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Clock;
import java.time.Instant;
import java.time.ZoneOffset;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

class AutomatedPaperTradingControllerTest {

    private static final String RUN = "2026-11-27-000660";
    private static final String APPLE = "2026-11-30-aapl";
    private static final String SHARED = "shared-2026-11-30";
    private static final String REPORT_URL = "/api/v1/paper-trading/automated/reports";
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
            directory.toString(), RUN, APPLE, SHARED, CLOCK);
        var response = controller.getDashboard(null).getBody().data();
        assertThat(response.snapshot().path("runId").asText()).isEqualTo(RUN);
        assertThat(response.runs()).extracting(AutomatedPaperTradingController.RunOption::runId)
            .containsExactly(RUN, APPLE);
        var selected = controller.getDashboard(APPLE).getBody().data();
        assertThat(selected.snapshot().path("runId").asText()).isEqualTo(APPLE);
        assertThat(selected.runs().get(1).market()).isEqualTo("NASDAQ");
        assertThat(controller.getDashboard("../" + APPLE).getBody().data().available()).isFalse();
    }

    @Test
    void servesRuntimePublishedDashboardsAndReportsAlongsideLegacyRuns() throws Exception {
        String dynamic = "auto-nasdaq-msft";
        writeSnapshot(RUN, "2026-11-27T18:00:00+09:00", "KRX");
        writeSnapshot(dynamic, "2026-11-27T18:00:00+09:00", "NASDAQ");
        Files.writeString(directory.resolve(dynamic).resolve("final.md"), "# 등록 실행 보고서");
        var controller = controller(true, RUN);

        assertThat(controller.getDashboard(dynamic).getBody().data().runs())
            .extracting(AutomatedPaperTradingController.RunOption::runId).containsExactly(RUN, dynamic);
        assertThat(controller.getReport("final", dynamic, false).getBody().data().markdown())
            .isEqualTo("# 등록 실행 보고서");
    }

    @Test
    void listsPublishedDatesAndReadsDailyAndFinalReportsWithoutADashboard() throws Exception {
        Path daily = Files.createDirectories(directory.resolve(RUN).resolve("daily"));
        Files.writeString(daily.resolve("2026-11-27.md"), "# SK하이닉스 일별\n");
        Files.writeString(daily.resolve("2026-11-30.md"), "# 주문과 체결\n");
        Files.writeString(daily.resolve("2026-11-31.md"), "invalid day");
        Files.writeString(daily.resolve("2026-12-01.md.tmp"), "unpublished");
        var controller = controller(true, RUN);
        var index = controller.getReports(null, false).getBody().data();
        assertThat(index.tradingDays()).containsExactly("2026-11-30", "2026-11-27");
        assertThat(index.finalAvailable()).isFalse();
        assertThatThrownBy(() -> controller.getReport("final", null, false))
            .isInstanceOfSatisfying(ApiException.class, error ->
                assertThat(error.getErrorCode()).isEqualTo(ErrorCode.RESOURCE_NOT_FOUND));

        Files.writeString(directory.resolve(RUN).resolve("final.md"), "# 종목 최종\n");
        Path shared = Files.createDirectories(directory.resolve(SHARED));
        Files.writeString(shared.resolve("final.md"), "# 공유 계좌 최종\n");
        var mvc = MockMvcBuilders.standaloneSetup(controller).build();
        mvc.perform(get(REPORT_URL).param("runId", RUN))
            .andExpect(status().isOk()).andExpect(header().string("Cache-Control", "no-store"))
            .andExpect(jsonPath("$.data.finalAvailable").value(true))
            .andExpect(jsonPath("$.data.sharedEnabled").value(true));
        mvc.perform(get(REPORT_URL + "/2026-11-30").param("runId", RUN))
            .andExpect(status().isOk()).andExpect(jsonPath("$.data.markdown").value("# 주문과 체결\n"));
        mvc.perform(get(REPORT_URL + "/final").param("shared", "true"))
            .andExpect(status().isOk()).andExpect(jsonPath("$.data.markdown").value("# 공유 계좌 최종\n"));
        mvc.perform(get(REPORT_URL + "/final"))
            .andExpect(status().isOk()).andExpect(jsonPath("$.data.markdown").value("# 종목 최종\n"));
    }

    @Test
    void rejectsUnconfiguredScopesAndNonReportFiles() throws Exception {
        Path folder = Files.createDirectories(directory.resolve(RUN));
        Files.writeString(folder.resolve("dashboard.json"), "{}");
        var controller = controller(true, RUN);
        assertThatThrownBy(() -> controller.getReport("dashboard.json", RUN, false))
            .isInstanceOf(ApiException.class);
        assertThatThrownBy(() -> controller.getReport("../final", RUN, false))
            .isInstanceOf(ApiException.class);
        assertThatThrownBy(() -> controller.getReports(SHARED, false))
            .isInstanceOf(ApiException.class);
        assertThatThrownBy(() -> controller.getReports(RUN, true))
            .isInstanceOf(ApiException.class);
        assertThatThrownBy(() -> controller(false, RUN).getReports(null, false))
            .isInstanceOf(ApiException.class);
    }

    private AutomatedPaperTradingController controller(boolean enabled, String run) {
        var personal = new PersonalModeProperties(enabled, 1L, "local", "local@example.com");
        return new AutomatedPaperTradingController(new ObjectMapper(), personal,
            directory.toString(), run, "", SHARED, CLOCK);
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
