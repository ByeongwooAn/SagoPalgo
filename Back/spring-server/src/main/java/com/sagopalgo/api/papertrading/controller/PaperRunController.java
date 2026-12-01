package com.sagopalgo.api.papertrading.controller;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.sagopalgo.api.common.exception.ApiException;
import com.sagopalgo.api.common.exception.ErrorCode;
import com.sagopalgo.api.common.response.ApiResponse;
import com.sagopalgo.api.config.PersonalModeProperties;
import java.io.IOException;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.time.Duration;
import java.util.Locale;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.CacheControl;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PutMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

@RestController
@RequestMapping("/api/v1/paper-trading/automated/runs")
public class PaperRunController {
    private final PersonalModeProperties personal;
    private final ObjectMapper mapper;
    private final String runtime;
    private final HttpClient client = HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(2)).build();

    public PaperRunController(PersonalModeProperties personal, ObjectMapper mapper,
                              @Value("${SAGOPALGO_PAPER_RUNTIME_URL:}") String runtime) {
        this.personal = personal;
        this.mapper = mapper;
        this.runtime = runtime.replaceAll("/+$", "");
    }

    @GetMapping
    public ResponseEntity<ApiResponse<JsonNode>> list() {
        return forward("", null, "자동 모의매매 종목을 조회했습니다.");
    }

    @PutMapping("/{market}/{symbol}")
    public ResponseEntity<ApiResponse<JsonNode>> add(@PathVariable String market, @PathVariable String symbol) {
        String code = symbol.strip().toUpperCase(Locale.ROOT);
        if (!("KRX".equals(market) && code.matches("[0-9]{6}"))
            && !("NASDAQ".equals(market) && code.matches("[A-Z]{1,5}"))) {
            throw new ApiException(ErrorCode.VALIDATION_ERROR, "시장과 종목코드 형식을 확인하세요.");
        }
        return forward("/" + market + "/" + code, "", "자동 모의매매 종목을 등록했습니다.");
    }

    @PutMapping("/{runId:[a-z0-9-]+}/state")
    public ResponseEntity<ApiResponse<JsonNode>> setState(@PathVariable String runId, @RequestBody JsonNode body) {
        if (runId.length() > 64 || !body.path("enabled").isBoolean()) {
            throw new ApiException(ErrorCode.VALIDATION_ERROR, "중지·재개 상태를 지정하세요.");
        }
        return forward("/" + runId + "/state", "{\"enabled\":" + body.path("enabled").asBoolean() + "}",
            "자동 모의매매 실행 상태를 저장했습니다.");
    }

    @PutMapping("/{runId:[a-z0-9-]+}/order-sizing")
    public ResponseEntity<ApiResponse<JsonNode>> setOrderSizing(@PathVariable String runId, @RequestBody JsonNode body) {
        String json = body.toString();
        if (runId.length() > 64 || !body.isObject() || json.length() > 256) {
            throw new ApiException(ErrorCode.VALIDATION_ERROR, "매수·매도 거래 설정을 확인하세요.");
        }
        return forward("/" + runId + "/order-sizing", json, "자동 모의매매 거래 설정을 저장했습니다.");
    }

    private ResponseEntity<ApiResponse<JsonNode>> forward(String path, String body, String message) {
        if (!personal.enabled() || runtime.isBlank()) {
            throw new ApiException(ErrorCode.RESOURCE_NOT_FOUND, "자동 모의매매 종목 관리를 사용할 수 없습니다.");
        }
        var request = HttpRequest.newBuilder(URI.create(runtime + "/runs" + path)).timeout(Duration.ofSeconds(8));
        if (body != null) {
            request.header("Content-Type", "application/json").PUT(HttpRequest.BodyPublishers.ofString(body));
        }
        try {
            var response = client.send(request.build(), HttpResponse.BodyHandlers.ofInputStream());
            try (var input = response.body()) {
                byte[] bytes = input.readNBytes(32 * 1024 + 1);
                if (bytes.length > 32 * 1024) {
                    throw unavailable();
                }
                JsonNode data = mapper.readTree(bytes);
                if (response.statusCode() == 200 && data != null) {
                    return ResponseEntity.ok().cacheControl(CacheControl.noStore()).body(ApiResponse.success(data, message));
                }
                if (data != null && response.statusCode() == 400) {
                    throw new ApiException(ErrorCode.VALIDATION_ERROR, data.path("message").asText());
                }
                if (response.statusCode() == 404) {
                    throw new ApiException(ErrorCode.RESOURCE_NOT_FOUND, "등록된 모의매매 종목이 없습니다.");
                }
                throw unavailable();
            }
        } catch (IOException exception) {
            throw unavailable();
        } catch (InterruptedException exception) {
            Thread.currentThread().interrupt();
            throw unavailable();
        }
    }

    private static ApiException unavailable() {
        return new ApiException(ErrorCode.PAPER_RUNTIME_UNAVAILABLE,
            "자동 모의매매 실행 서비스에서 응답을 확인하지 못했습니다. 종목 목록에서 저장 상태를 다시 확인하세요.");
    }
}
