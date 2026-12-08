(() => {
  "use strict";

  const SIGNALS = ["tc1", "tc2", "cc", "imtr"];
  const IPH_SIGNAL = "iph";
  const CHANNEL_IDS = { tc1: 1, tc2: 2, cc: 3, imtr: 5, iph: 4 };
  const BRIDGE_PROTOCOL = "current-plus-iph-v2";
  const LOOP_V_FULL_SCALE_ADC = 4.752;
  const IPH_ADC_FULL_SCALE_V = 3.33;
  const IPH_EXPECTED_ADC_V = [0, 0.831, 1.665, 2.4975, 3.33];
  const POLL_INTERVAL_MS = 700;
  let polling = false;
  let currentRunId = "";
  let currentPhase = "";
  let selectionResult = null;
  let captureResult = null;
  let pointResult = null;
  let pointKey = "";
  let applyResult = null;
  let lastStatusRunId = "";

  function setPageStatus(message, failed = false) {
    let status = document.getElementById("ats-offset-bridge-status");
    if (!status) {
      status = document.createElement("div");
      status.id = "ats-offset-bridge-status";
      Object.assign(status.style, {
        position: "fixed",
        top: "12px",
        right: "12px",
        zIndex: "2147483647",
        maxWidth: "min(520px, calc(100vw - 24px))",
        padding: "9px 12px",
        borderRadius: "6px",
        color: "#fff",
        background: "#174f36",
        boxShadow: "0 2px 8px rgba(0,0,0,.35)",
        font: "13px/1.4 sans-serif",
      });
      document.body.appendChild(status);
    }
    const displayMessage = /extension context invalidated/i.test(message)
      ? "The ATS extension was reloaded. Refresh this MV BCM tab to reconnect."
      : message;
    status.textContent = `ATS calibration: ${displayMessage}`;
    status.style.background = failed ? "#8b2424" : "#174f36";
  }

  function sendMessage(message) {
    return new Promise((resolve) => {
      chrome.runtime.sendMessage(message, (response) => {
        if (chrome.runtime.lastError) {
          resolve({ ok: false, error: chrome.runtime.lastError.message });
          return;
        }
        resolve(response || { ok: false, error: "ATS extension did not respond" });
      });
    });
  }

  async function reportEvent(runId, event, detail = "", payload = {}) {
    return sendMessage({
      type: "report-offset-event",
      event: { run_id: runId, event, detail, ...payload },
    });
  }

  function selectSignals(signals) {
    const container = document.getElementById("signal-checks");
    if (!container) {
      throw new Error("Signal checkboxes are not available on the calibration page");
    }

    const checkboxes = Array.from(container.querySelectorAll('input[type="checkbox"]'));
    const bySignal = new Map(checkboxes.map((checkbox) => [checkbox.value.toLowerCase(), checkbox]));
    for (const signal of signals) {
      const checkbox = bySignal.get(signal);
      if (!checkbox) {
        throw new Error(`The calibration page is missing the ${signal.toUpperCase()} checkbox`);
      }
      if (checkbox.disabled) {
        throw new Error(`${signal.toUpperCase()} is disabled on the calibration page`);
      }
    }

    for (const checkbox of checkboxes) {
      const shouldBeSelected = signals.includes(checkbox.value.toLowerCase());
      if (checkbox.disabled && checkbox.checked !== shouldBeSelected) {
        throw new Error(
          `The disabled ${checkbox.value.toUpperCase()} selection conflicts with this calibration group`,
        );
      }
      if (!checkbox.disabled) {
        checkbox.checked = shouldBeSelected;
      }
    }
    bySignal.get(signals[0]).dispatchEvent(new Event("change", { bubbles: true }));

    const selected = checkboxes
      .filter((checkbox) => checkbox.checked)
      .map((checkbox) => checkbox.value.toLowerCase())
      .sort();
    if (selected.join(",") !== [...signals].sort().join(",")) {
      throw new Error(
        `The calibration page did not select exactly ${signals.map((signal) => signal.toUpperCase()).join(", ")}`,
      );
    }
  }

  function selectOffsetSignals() {
    selectSignals(SIGNALS);
  }

  function resetCalibrationDraft() {
    const resetButton = document.getElementById("btn-reset-group");
    if (!resetButton || resetButton.disabled) {
      throw new Error("Reset group draft is unavailable on the calibration page");
    }
    resetButton.click();
  }

  function captureOffsetsOnPage(signals = SIGNALS) {
    selectSignals(signals);
    const captureButton = document.getElementById("btn-capture-offset");
    if (!captureButton || captureButton.disabled) {
      throw new Error("Capture offsets from live is unavailable on the calibration page");
    }
    captureButton.click();

    const rows = Array.from(document.querySelectorAll("#offset-rows tr"));
    if (rows.length !== signals.length) {
      throw new Error("The MV BCM offset table did not show all selected signals");
    }
    const fullScale = signals.includes(IPH_SIGNAL)
      ? IPH_ADC_FULL_SCALE_V
      : LOOP_V_FULL_SCALE_ADC;
    for (let index = 0; index < signals.length; index += 1) {
      const cells = rows[index].querySelectorAll("td");
      if (
        cells.length < 4 ||
        cells[0].textContent.trim().toLowerCase() !== signals[index] ||
        !Number.isFinite(Number(cells[3].textContent.trim()))
      ) {
        throw new Error(`The MV BCM page did not display a captured offset for ${signals[index].toUpperCase()}`);
      }
      if (Math.abs(Number(cells[3].textContent.trim())) > fullScale * 0.01) {
        throw new Error(
          `${signals[index].toUpperCase()} offset is outside the MV BCM page's ±1% tolerance`,
        );
      }
    }
  }

  function captureCalibrationPoint(state) {
    selectOffsetSignals();
    const reference = Number(state.current_reference_ma);
    const referenceSelect = document.getElementById("inject-ref");
    if (
      !Number.isFinite(reference) ||
      !referenceSelect ||
      !Array.from(referenceSelect.options).some((option) => Number(option.value) === reference)
    ) {
      throw new Error(`The MV BCM page does not offer a ${state.current_reference_ma} mA nominal`);
    }
    referenceSelect.value = String(reference);
    referenceSelect.dispatchEvent(new Event("change", { bubbles: true }));

    const captureButton = document.getElementById("btn-capture-point");
    if (!captureButton || captureButton.disabled) {
      throw new Error("Capture measured is unavailable on the MV BCM page");
    }
    captureButton.click();

    const rows = Array.from(document.querySelectorAll("#meas-rows tr"));
    if (rows.length !== SIGNALS.length) {
      throw new Error("The MV BCM measured-value table did not show all four signals");
    }
    const measurements = rows.map((row, index) => {
      const cells = row.querySelectorAll("td");
      const measuredV = cells.length > 1 ? Number(cells[1].textContent.trim()) : NaN;
      if (
        cells.length < 2 ||
        cells[0].textContent.trim().toLowerCase() !== SIGNALS[index] ||
        !Number.isFinite(measuredV)
      ) {
        throw new Error(`No measured ADC value was captured for ${SIGNALS[index].toUpperCase()}`);
      }
      const expectedV = (reference - 12) * (LOOP_V_FULL_SCALE_ADC / 8);
      const toleranceBase = Math.abs(expectedV) < 1e-6
        ? LOOP_V_FULL_SCALE_ADC
        : Math.abs(expectedV);
      if (Math.abs(measuredV - expectedV) > toleranceBase * 0.05) {
        throw new Error(
          `${SIGNALS[index].toUpperCase()} at ${reference} mA is outside the MV BCM page's ±5% tolerance`,
        );
      }
      return {
        signal: SIGNALS[index],
        channel_id: CHANNEL_IDS[SIGNALS[index]],
        measured_v: measuredV,
      };
    });

    const processButton = document.getElementById("btn-process-point");
    if (!processButton || processButton.disabled) {
      throw new Error("Proceed to calibration is unavailable after Capture measured");
    }
    processButton.click();

    const coefficientRows = Array.from(document.querySelectorAll("#coeff-rows tr"));
    if (coefficientRows.length !== SIGNALS.length) {
      throw new Error("The MV BCM segment table did not show all four signals");
    }
    for (const row of coefficientRows) {
      const cells = row.querySelectorAll("td");
      if (
        cells.length < 5 ||
        Number(cells[4].textContent.trim()) !== Number(state.point_number)
      ) {
        throw new Error(
          `The MV BCM page did not add point ${state.point_number} for every signal`,
        );
      }
    }

    return {
      payload: {
        point_number: Number(state.point_number),
        reference_ma: reference,
        measurements,
      },
    };
  }

  function captureIphCalibrationPoint(state) {
    selectSignals([IPH_SIGNAL]);
    const referenceMv = Number(state.current_reference_mv);
    const outputVrms = Number(state.current_output_vrms);
    const pointNumber = Number(state.point_number);
    const referenceSelect = document.getElementById("inject-ref");
    const selectedOption = Array.from(referenceSelect?.options || []).find((option) => {
      const match = option.textContent.trim().match(/^(-?[\d.]+)\s*mV$/i);
      return match && Math.abs(Number(match[1]) - referenceMv) < 0.001;
    });
    if (!selectedOption || !Number.isFinite(outputVrms)) {
      throw new Error(`The MV BCM page does not offer the ${referenceMv} mV IPH nominal`);
    }
    referenceSelect.value = selectedOption.value;
    referenceSelect.dispatchEvent(new Event("change", { bubbles: true }));

    const captureButton = document.getElementById("btn-capture-point");
    if (!captureButton || captureButton.disabled) {
      throw new Error("Capture measured is unavailable for IPH on the MV BCM page");
    }
    captureButton.click();

    const rows = Array.from(document.querySelectorAll("#meas-rows tr"));
    if (rows.length !== 1) {
      throw new Error("The MV BCM measured-value table did not show only IPH");
    }
    const cells = rows[0].querySelectorAll("td");
    const measuredV = cells.length > 1 ? Number(cells[1].textContent.trim()) : NaN;
    if (
      cells.length < 2 ||
      cells[0].textContent.trim().toLowerCase() !== IPH_SIGNAL ||
      !Number.isFinite(measuredV)
    ) {
      throw new Error("No measured ADC value was captured for IPH");
    }
    const expectedV = IPH_EXPECTED_ADC_V[pointNumber - 1];
    if (!Number.isFinite(expectedV)) {
      throw new Error(`Invalid IPH point number ${pointNumber}`);
    }
    const toleranceBase = Math.abs(expectedV) < 1e-6
      ? IPH_ADC_FULL_SCALE_V
      : Math.abs(expectedV);
    if (Math.abs(measuredV - expectedV) > toleranceBase * 0.05) {
      throw new Error(
        `IPH at ${referenceMv} mV is outside the MV BCM page's ±5% tolerance`,
      );
    }

    const processButton = document.getElementById("btn-process-point");
    if (!processButton || processButton.disabled) {
      throw new Error("Proceed to calibration is unavailable after the IPH measurement");
    }
    processButton.click();

    const coefficientRows = Array.from(document.querySelectorAll("#coeff-rows tr"));
    if (coefficientRows.length !== 1) {
      throw new Error("The MV BCM segment table did not show only IPH");
    }
    const coefficientCells = coefficientRows[0].querySelectorAll("td");
    if (
      coefficientCells.length < 5 ||
      Number(coefficientCells[4].textContent.trim()) !== pointNumber
    ) {
      throw new Error(`The MV BCM page did not add IPH point ${pointNumber}`);
    }

    return {
      payload: {
        point_number: pointNumber,
        reference_mv: referenceMv,
        output_vrms: outputVrms,
        measurements: [{
          signal: IPH_SIGNAL,
          channel_id: CHANNEL_IDS[IPH_SIGNAL],
          measured_v: measuredV,
        }],
      },
    };
  }

  function waitForCalibrationApply(previousVersion, timeoutMs = 20000) {
    return new Promise((resolve, reject) => {
      const deadline = Date.now() + timeoutMs;
      const timer = setInterval(() => {
        const dialog = document.getElementById("cal-dialog");
        const title = document.getElementById("cal-dialog-title");
        const body = document.getElementById("cal-dialog-body");
        const version = Number(document.getElementById("cal-version")?.textContent);
        const dialogTitle = title?.textContent.trim() || "";

        if (dialogTitle === "Apply failed") {
          clearInterval(timer);
          const error = body?.textContent.trim() || "MV BCM rejected the calibration apply";
          document.getElementById("cal-dialog-ok")?.click();
          reject(new Error(error));
          return;
        }
        if (Number.isFinite(version) && version > previousVersion) {
          if (dialogTitle === "Calibration corrupted") {
            clearInterval(timer);
            reject(new Error("MV BCM saved the calibration as corrupt; ATS will not report success"));
            return;
          }
          if (dialogTitle !== "Applied" || dialog?.hidden) {
            return;
          }
          document.getElementById("cal-dialog-ok")?.click();
          clearInterval(timer);
          resolve({ version });
          return;
        }
        if (Date.now() >= deadline) {
          clearInterval(timer);
          reject(new Error("Timed out waiting for the MV BCM calibration write"));
        }
      }, 100);
    });
  }

  async function applyCalibrationOnPage(signals = SIGNALS) {
    const coefficientRows = Array.from(document.querySelectorAll("#coeff-rows tr"));
    if (coefficientRows.length !== signals.length) {
      throw new Error("The MV BCM segment table is incomplete");
    }
    for (const row of coefficientRows) {
      const cells = row.querySelectorAll("td");
      if (
        cells.length < 5 ||
        !cells[2].textContent.includes("4 (piecewise)") ||
        Number(cells[4].textContent.trim()) !== 5
      ) {
        throw new Error("The MV BCM page does not show five points and four segments for every selected signal");
      }
    }

    const recomputeButton = document.getElementById("btn-compute");
    const applyButton = document.getElementById("btn-confirm-apply");
    if (!recomputeButton || recomputeButton.disabled || !applyButton || applyButton.disabled) {
      throw new Error("Recompute segments or Confirm & apply is unavailable on the MV BCM page");
    }
    recomputeButton.click();
    const previousVersion = Number(document.getElementById("cal-version")?.textContent);
    if (!Number.isFinite(previousVersion)) {
      throw new Error("The MV BCM calibration version is unavailable");
    }

    applyButton.click();
    const dialog = document.getElementById("cal-dialog");
    const title = document.getElementById("cal-dialog-title")?.textContent.trim();
    const body = document.getElementById("cal-dialog-body")?.textContent.toLowerCase() || "";
    if (
      dialog?.hidden ||
      title !== "Confirm calibration" ||
      !signals.every((signal) => body.includes(signal))
    ) {
      throw new Error(
        `MV BCM did not show the expected four-signal confirmation (received "${title || "no dialog"}")`,
      );
    }

    const confirmButton = document.getElementById("cal-dialog-ok");
    if (!confirmButton || confirmButton.disabled) {
      throw new Error("The MV BCM confirmation button is unavailable");
    }
    confirmButton.click();
    return waitForCalibrationApply(previousVersion);
  }

  async function reportResult(runId, result, successEvent, failureEvent) {
    if (result.reported) {
      return;
    }
    const event = result.error ? failureEvent : successEvent;
    const response = await reportEvent(
      runId,
      event,
      result.error || "",
      result.payload || {},
    );
    if (response.ok) {
      result.reported = true;
    } else {
      setPageStatus(response.error || "Cannot report calibration status to ATS", true);
    }
  }

  async function pollOffsetCalibration() {
    if (polling) {
      return;
    }
    polling = true;
    try {
      const response = await sendMessage({ type: "read-offset-status" });
      if (!response.ok) {
        setPageStatus(response.error || "Cannot connect to ATS", true);
        return;
      }

      const state = response.data;
      if (!state.run_id) {
        return;
      }
      if (state.run_id !== currentRunId) {
        currentRunId = state.run_id;
        currentPhase = "";
        selectionResult = null;
        captureResult = null;
        pointResult = null;
        pointKey = "";
        applyResult = null;
      }

      if (state.calibration_phase !== currentPhase) {
        currentPhase = state.calibration_phase || "current";
        selectionResult = null;
        captureResult = null;
        pointResult = null;
        pointKey = "";
        applyResult = null;
      }

      const signals = Array.isArray(state.signals) ? state.signals : SIGNALS;
      const isIph = state.calibration_phase === "iph";
      if (
        state.running &&
        ["awaiting_browser_selection", "awaiting_iph_selection"].includes(state.stage)
      ) {
        if (!selectionResult) {
          try {
            selectSignals(signals);
            resetCalibrationDraft();
            selectionResult = {
              error: "",
              payload: {
                bridge_protocol: BRIDGE_PROTOCOL,
                signals,
              },
            };
          } catch (error) {
            selectionResult = { error: error.message || String(error) };
          }
        }
        await reportResult(
          currentRunId,
          selectionResult,
          "signals_selected",
          "selection_failed",
        );
        setPageStatus(
          selectionResult.error
            ? selectionResult.error
            : `${signals.map((signal) => signal.toUpperCase()).join(", ")} selected; waiting for ATS`,
          Boolean(selectionResult.error),
        );
        return;
      }

      if (
        state.running &&
        ["updating_calibration_page", "updating_iph_offset_page"].includes(state.stage)
      ) {
        if (!captureResult) {
          try {
            captureOffsetsOnPage(signals);
            captureResult = { error: "" };
          } catch (error) {
            captureResult = { error: error.message || String(error) };
          }
        }
        await reportResult(
          currentRunId,
          captureResult,
          "capture_applied",
          "capture_failed",
        );
        setPageStatus(
          captureResult.error
            ? captureResult.error
            :
            `${isIph ? "IPH zero offset" : "Offsets"} captured and displayed below`,
          Boolean(captureResult.error),
        );
        return;
      }

      if (
        state.running &&
        ["capturing_point", "capturing_iph_point"].includes(state.stage)
      ) {
        const nextPointKey = isIph
          ? `${currentPhase}:${state.point_number}:${state.current_reference_mv}`
          : `${currentPhase}:${state.point_number}:${state.current_reference_ma}`;
        if (pointKey !== nextPointKey) {
          pointKey = nextPointKey;
          pointResult = null;
        }
        if (!pointResult) {
          try {
            pointResult = isIph
              ? captureIphCalibrationPoint(state)
              : captureCalibrationPoint(state);
          } catch (error) {
            pointResult = { error: error.message || String(error) };
          }
        }
        await reportResult(
          currentRunId,
          pointResult,
          "point_captured",
          "point_failed",
        );
        setPageStatus(
          pointResult.error
            ? pointResult.error
            : isIph
              ? `IPH point ${state.point_number}/5 captured at ${state.current_reference_mv} mV`
              : `Point ${state.point_number}/5 captured at ${state.current_reference_ma} mA`,
          Boolean(pointResult.error),
        );
        return;
      }

      if (
        state.running &&
        ["applying_calibration", "applying_iph_calibration"].includes(state.stage)
      ) {
        if (!applyResult) {
          try {
            applyResult = { payload: await applyCalibrationOnPage(signals) };
          } catch (error) {
            applyResult = { error: error.message || String(error) };
          }
        }
        await reportResult(
          currentRunId,
          applyResult,
          "calibration_applied",
          "calibration_failed",
        );
        setPageStatus(
          applyResult.error
            ? applyResult.error
            :
            `${isIph ? "IPH" : "Current-loop"} calibration applied to the MV BCM board`,
          Boolean(applyResult.error),
        );
        return;
      }

      if (state.run_id !== lastStatusRunId || state.done) {
        lastStatusRunId = state.run_id;
        if (state.stage === "complete") {
          setPageStatus("Automatic current-loop and IPH calibration complete");
        } else if (state.error) {
          setPageStatus(state.error, true);
        } else if (state.running) {
          setPageStatus(`ATS run in progress (${state.stage.replace(/_/g, " ")})`);
        }
      }
    } catch (error) {
      setPageStatus(error.message || String(error), true);
    } finally {
      polling = false;
    }
  }

  setInterval(() => {
    void pollOffsetCalibration();
  }, POLL_INTERVAL_MS);
  void pollOffsetCalibration();
})();
