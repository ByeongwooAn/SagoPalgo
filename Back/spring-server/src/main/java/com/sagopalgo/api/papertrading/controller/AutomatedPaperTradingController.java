package com.sagopalgo.api.papertrading.controller;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.sagopalgo.api.common.response.ApiResponse;
import com.sagopalgo.api.config.PersonalModeProperties;
import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Clock;
import java.time.Instant;
import java.time.OffsetDateTime;
import java.time.format.DateTimeParseException;
import java.util.Arrays;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.stream.Stream;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.CacheControl;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

/** Reads the published dashboard for the configured local paper-trading trial. */
@RestController
public class AutomatedPaperTradingController {

    private static final int MAX_SNAPSHOT_BYTES = 1024 * 1024;

    private final ObjectMapper objectMapper;
    private final Clock clock;
    private final String runId;
    private final Path root;
    private final List<String> runIds;

    @Autowired
    public AutomatedPaperTradingController(
        ObjectMapper objectMapper,
        PersonalModeProperties personal,
        @Value("${SAGOPALGO_PAPER_TRIAL_DIRECTORY:}") String directory,
        @Value("${SAGOPALGO_PAPER_TRIAL_ID:2026-11-27-000660}") String runId,
        @Value("${SAGOPALGO_PAPER_ADDITIONAL_TRIALS:}") String additionalTrials
    ) {
        this(objectMapper, personal, directory, runId, additionalTrials, Clock.systemUTC());
    }

    AutomatedPaperTradingController(
        ObjectMapper objectMapper, PersonalModeProperties personal, String directory, String runId,
        String additionalTrials, Clock clock
    ) {
        this.objectMapper = objectMapper;
        this.clock = clock;
        this.runId = runId;
        this.root = personal.enabled() && !directory.isBlank() ? Path.of(directory) : null;
        this.runIds = Stream.concat(Stream.of(runId), Arrays.stream(additionalTrials.split(",")))
            .map(String::trim).filter(id -> id.matches("[a-z0-9]+(?:-[a-z0-9]+)*"))
            .distinct().limit(24).toList();
    }

    @GetMapping("/api/v1/paper-trading/automated")
    public ResponseEntity<ApiResponse<DashboardResponse>> getDashboard(
        @RequestParam(name = "runId", required = false) String selectedRun
    ) {
        return ResponseEntity.ok().cacheControl(CacheControl.noStore()).body(ApiResponse.success(
            readDashboard(selectedRun), "자동 모의매매 현황을 조회했습니다."
        ));
    }

    private DashboardResponse readDashboard(String selectedRun) {
        if (root == null || (selectedRun != null && !runIds.contains(selectedRun))) {
            return new DashboardResponse(false, false, null, List.of());
        }
        var available = new LinkedHashMap<String, LoadedDashboard>();
        for (String id : runIds) {
            var dashboard = load(id);
            if (dashboard != null) {
                available.put(id, dashboard);
            }
        }
        var runs = available.entrySet().stream().map(entry -> {
            var snapshot = entry.getValue().snapshot();
            return new RunOption(entry.getKey(), snapshot.path("stockCode").asText(),
                snapshot.path("stockName").asText(entry.getKey()), snapshot.path("market").asText("KRX"));
        }).toList();
        var selected = selectedRun != null ? available.get(selectedRun)
            : available.getOrDefault(runId, available.values().stream().findFirst().orElse(null));
        return selected == null ? new DashboardResponse(false, false, null, runs)
            : new DashboardResponse(true, selected.online(), selected.snapshot(), runs);
    }

    private LoadedDashboard load(String id) {
        try (var file = Files.newInputStream(root.resolve(id).resolve("dashboard.json"))) {
            byte[] bytes = file.readNBytes(MAX_SNAPSHOT_BYTES + 1);
            if (bytes.length > MAX_SNAPSHOT_BYTES) {
                return null;
            }
            JsonNode snapshot = objectMapper.readTree(bytes);
            if (snapshot == null || snapshot.path("schemaVersion").asInt() != 1
                || !id.equals(snapshot.path("runId").asText())
                || !snapshot.path("entry").isObject() || !snapshot.path("portfolio").isObject()
                || !snapshot.path("fills").isArray() || !snapshot.path("closedDays").isArray()) {
                return null;
            }
            Instant published = OffsetDateTime.parse(snapshot.path("publishedAt").asText()).toInstant();
            Instant current = clock.instant();
            boolean online = !published.isAfter(current.plusSeconds(5)) && !published.isBefore(current.minusSeconds(120));
            return new LoadedDashboard(online, snapshot);
        } catch (IOException | DateTimeParseException exception) {
            return null;
        }
    }

    private record LoadedDashboard(boolean online, JsonNode snapshot) {}

    public record RunOption(String runId, String stockCode, String stockName, String market) {}

    public record DashboardResponse(boolean available, boolean online, JsonNode snapshot, List<RunOption> runs) {}
}
