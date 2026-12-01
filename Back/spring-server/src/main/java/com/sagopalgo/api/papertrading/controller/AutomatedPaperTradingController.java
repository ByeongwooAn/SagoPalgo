package com.sagopalgo.api.papertrading.controller;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.sagopalgo.api.common.exception.ApiException;
import com.sagopalgo.api.common.exception.ErrorCode;
import com.sagopalgo.api.common.response.ApiResponse;
import com.sagopalgo.api.config.PersonalModeProperties;
import java.io.IOException;
import java.io.UncheckedIOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.LinkOption;
import java.nio.file.NoSuchFileException;
import java.nio.file.Path;
import java.time.Clock;
import java.time.Instant;
import java.time.LocalDate;
import java.time.OffsetDateTime;
import java.time.format.DateTimeParseException;
import java.util.Arrays;
import java.util.Comparator;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.regex.Pattern;
import java.util.stream.Stream;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.CacheControl;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

/** Reads published dashboards and reports for the configured local paper-trading trials. */
@RestController
public class AutomatedPaperTradingController {

    private static final int MAX_SNAPSHOT_BYTES = 1024 * 1024;
    private static final int MAX_REPORT_BYTES = 1024 * 1024;
    private static final Pattern TRADING_DAY = Pattern.compile("[0-9]{4}-[0-9]{2}-[0-9]{2}");
    private static final Pattern REGISTERED_RUN = Pattern.compile("auto-(?:krx-[0-9]{6}|nasdaq-[a-z]{1,5})");
    private static final String URL = "/api/v1/paper-trading/automated";

    private final ObjectMapper objectMapper;
    private final Clock clock;
    private final String runId;
    private final Path root;
    private final List<String> runIds;
    private final String sharedReportId;

    @Autowired
    public AutomatedPaperTradingController(
        ObjectMapper objectMapper,
        PersonalModeProperties personal,
        @Value("${SAGOPALGO_PAPER_TRIAL_DIRECTORY:}") String directory,
        @Value("${SAGOPALGO_PAPER_TRIAL_ID:2026-11-27-000660}") String runId,
        @Value("${SAGOPALGO_PAPER_ADDITIONAL_TRIALS:}") String additionalTrials,
        @Value("${SAGOPALGO_PAPER_SHARED_REPORT_ID:}") String sharedReportId
    ) {
        this(objectMapper, personal, directory, runId, additionalTrials, sharedReportId, Clock.systemUTC());
    }

    AutomatedPaperTradingController(
        ObjectMapper objectMapper, PersonalModeProperties personal, String directory, String runId,
        String additionalTrials, String sharedReportId, Clock clock
    ) {
        this.objectMapper = objectMapper;
        this.clock = clock;
        this.runId = runId;
        this.root = personal.enabled() && !directory.isBlank() ? Path.of(directory) : null;
        this.runIds = Stream.concat(Stream.of(runId), Arrays.stream(additionalTrials.split(",")))
            .map(String::trim).filter(id -> id.matches("[a-z0-9]+(?:-[a-z0-9]+)*"))
            .distinct().limit(24).toList();
        this.sharedReportId = sharedReportId.startsWith("shared-") && isTradingDay(sharedReportId.substring(7))
            ? sharedReportId : null;
    }

    @GetMapping(URL)
    public ResponseEntity<ApiResponse<DashboardResponse>> getDashboard(
        @RequestParam(name = "runId", required = false) String selectedRun
    ) {
        return ResponseEntity.ok().cacheControl(CacheControl.noStore()).body(ApiResponse.success(
            readDashboard(selectedRun), "자동 모의매매 현황을 조회했습니다."
        ));
    }

    @GetMapping(URL + "/reports")
    public ResponseEntity<ApiResponse<ReportIndex>> getReports(
        @RequestParam(name = "runId", required = false) String selectedRun,
        @RequestParam(name = "shared", defaultValue = "false") boolean shared
    ) {
        Path folder = reportFolder(selectedRun, shared);
        try {
            List<String> tradingDays = List.of();
            Path daily = folder.resolve("daily");
            if (Files.isDirectory(folder, LinkOption.NOFOLLOW_LINKS)
                && Files.isDirectory(daily, LinkOption.NOFOLLOW_LINKS)) {
                try (var files = Files.list(daily)) {
                    tradingDays = files.filter(AutomatedPaperTradingController::reportExists)
                        .map(path -> path.getFileName().toString())
                        .filter(name -> name.endsWith(".md"))
                        .map(name -> name.substring(0, name.length() - 3))
                        .filter(AutomatedPaperTradingController::isTradingDay)
                        .sorted(Comparator.reverseOrder()).toList();
                }
            }
            boolean finalAvailable = Files.isDirectory(folder, LinkOption.NOFOLLOW_LINKS)
                && reportExists(folder.resolve("final.md"));
            return ResponseEntity.ok().cacheControl(CacheControl.noStore()).body(ApiResponse.success(
                new ReportIndex(tradingDays, finalAvailable, sharedReportId != null), "모의매매 보고서 목록을 조회했습니다."
            ));
        } catch (IOException | UncheckedIOException exception) {
            throw new ApiException(ErrorCode.INTERNAL_ERROR, exception);
        }
    }

    @GetMapping(URL + "/reports/{reportId}")
    public ResponseEntity<ApiResponse<ReportDocument>> getReport(
        @PathVariable String reportId,
        @RequestParam(name = "runId", required = false) String selectedRun,
        @RequestParam(name = "shared", defaultValue = "false") boolean shared
    ) {
        Path folder = reportFolder(selectedRun, shared);
        boolean finalReport = "final".equals(reportId);
        if (!finalReport && !isTradingDay(reportId)) {
            throw reportNotFound();
        }
        Path parent = finalReport ? folder : folder.resolve("daily");
        Path file = parent.resolve(reportId + ".md");
        if (!Files.isDirectory(folder, LinkOption.NOFOLLOW_LINKS)
            || !Files.isDirectory(parent, LinkOption.NOFOLLOW_LINKS) || !reportExists(file)) {
            throw reportNotFound();
        }
        try (var input = Files.newInputStream(file, LinkOption.NOFOLLOW_LINKS)) {
            byte[] bytes = input.readNBytes(MAX_REPORT_BYTES + 1);
            if (bytes.length > MAX_REPORT_BYTES) {
                throw new ApiException(ErrorCode.INTERNAL_ERROR, "모의매매 보고서의 조회 크기 제한을 초과했습니다.");
            }
            return ResponseEntity.ok().cacheControl(CacheControl.noStore()).body(ApiResponse.success(
                new ReportDocument(reportId, new String(bytes, StandardCharsets.UTF_8)), "모의매매 보고서를 조회했습니다."
            ));
        } catch (NoSuchFileException exception) {
            throw reportNotFound();
        } catch (IOException exception) {
            throw new ApiException(ErrorCode.INTERNAL_ERROR, exception);
        }
    }

    private Path reportFolder(String selectedRun, boolean shared) {
        String id = selectedRun == null ? runId : selectedRun;
        if (root == null || (shared ? selectedRun != null || sharedReportId == null : !allowedRuns().contains(id))) {
            throw reportNotFound();
        }
        return root.resolve(shared ? sharedReportId : id);
    }

    private static boolean reportExists(Path file) {
        return Files.isRegularFile(file, LinkOption.NOFOLLOW_LINKS);
    }

    private static boolean isTradingDay(String value) {
        if (!TRADING_DAY.matcher(value).matches()) {
            return false;
        }
        try {
            LocalDate.parse(value);
            return true;
        } catch (DateTimeParseException exception) {
            return false;
        }
    }

    private static ApiException reportNotFound() {
        return new ApiException(ErrorCode.RESOURCE_NOT_FOUND, "조회 가능한 모의매매 보고서가 없습니다.");
    }

    private DashboardResponse readDashboard(String selectedRun) {
        if (root == null) {
            return new DashboardResponse(false, false, null, List.of());
        }
        var allowed = allowedRuns();
        if (selectedRun != null && !allowed.contains(selectedRun)) {
            return new DashboardResponse(false, false, null, List.of());
        }
        var available = new LinkedHashMap<String, LoadedDashboard>();
        for (String id : allowed) {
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

    private LinkedHashSet<String> allowedRuns() {
        var allowed = new LinkedHashSet<>(runIds);
        if (Files.isDirectory(root)) {
            try (var files = Files.list(root)) {
                files.filter(path -> Files.isDirectory(path, LinkOption.NOFOLLOW_LINKS))
                    .map(path -> path.getFileName().toString())
                    .filter(id -> REGISTERED_RUN.matcher(id).matches()).sorted().limit(24)
                    .forEach(allowed::add);
            } catch (IOException | UncheckedIOException exception) {
                throw new ApiException(ErrorCode.INTERNAL_ERROR, exception);
            }
        }
        return allowed;
    }

    private LoadedDashboard load(String id) {
        Path folder = root.resolve(id);
        if (!Files.isDirectory(folder, LinkOption.NOFOLLOW_LINKS)) {
            return null;
        }
        try (var file = Files.newInputStream(folder.resolve("dashboard.json"), LinkOption.NOFOLLOW_LINKS)) {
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

    public record ReportIndex(List<String> tradingDays, boolean finalAvailable, boolean sharedEnabled) {}

    public record ReportDocument(String reportId, String markdown) {}
}
