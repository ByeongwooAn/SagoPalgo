package com.sagopalgo.api.papertrading.controller;

import static org.assertj.core.api.Assertions.assertThat;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.put;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.header;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.sagopalgo.api.config.PersonalModeProperties;
import com.sun.net.httpserver.HttpServer;
import java.net.InetSocketAddress;
import java.util.concurrent.atomic.AtomicReference;
import org.junit.jupiter.api.Test;
import org.springframework.http.MediaType;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

class PaperRunControllerTest {
    @Test
    void forwardsBothSizingSettingsToTheRegisteredRun() throws Exception {
        String suffix = "/auto-krx-035420/order-sizing";
        String json = """
            {"buy":{"mode":"SHARES","value":"3"},"sell":{"mode":"KRW","value":"50000"}}
            """;
        var received = new AtomicReference<String>();
        var runtime = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
        runtime.createContext("/runs" + suffix, exchange -> {
            try {
                received.set(exchange.getRequestMethod() + " " + exchange.getRequestURI().getPath());
                byte[] request = exchange.getRequestBody().readAllBytes();
                exchange.sendResponseHeaders(200, request.length);
                exchange.getResponseBody().write(request);
            } finally {
                exchange.close();
            }
        });
        runtime.start();
        try {
            var personal = new PersonalModeProperties(true, 1L, "local", "local@example.com");
            var api = MockMvcBuilders.standaloneSetup(new PaperRunController(
                personal, new ObjectMapper(), "http://127.0.0.1:" + runtime.getAddress().getPort())).build();
            api.perform(put("/api/v1/paper-trading/automated/runs" + suffix)
                    .contentType(MediaType.APPLICATION_JSON).content(json))
                .andExpect(status().isOk())
                .andExpect(header().string("Cache-Control", "no-store"))
                .andExpect(jsonPath("$.data.buy.value").value("3"))
                .andExpect(jsonPath("$.data.sell.value").value("50000"));
            assertThat(received.get()).isEqualTo("PUT /runs" + suffix);
        } finally {
            runtime.stop(0);
        }
    }
}
