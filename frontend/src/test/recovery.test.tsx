import { describe, expect, it } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { AppProvider } from "@/components/AppContext";
import { AppRoutes } from "@/App";
import { ANALYSIS_ID, mockApi, savedAnalysis } from "./mockApi";

function renderAt(path: string) {
  render(
    <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }} initialEntries={[path]}>
      <AppProvider><AppRoutes /></AppProvider>
    </MemoryRouter>,
  );
}

describe("recovers when the backend sleeps or restarts", () => {
  it("clears the unreachable banner once the backend wakes up", async () => {
    const { spy } = mockApi();
    const awake = spy.getMockImplementation()!;
    spy.mockImplementation(() => Promise.reject(new TypeError("Failed to fetch")));
    renderAt("/");
    expect(await screen.findByText(/Backend unreachable/)).toBeInTheDocument();
    spy.mockImplementation(awake);
    expect(await screen.findByTestId("demo-banner", {}, { timeout: 8000 })).toBeInTheDocument();
    expect(screen.queryByText(/Backend unreachable/)).not.toBeInTheDocument();
  }, 15_000); // waits for the real 5-second retry

  it("stops polling a run the server no longer has", async () => {
    const { spy } = mockApi({ [`/api/analyses/${ANALYSIS_ID}`]: () => ({ ...savedAnalysis.status, status: "running" }) });
    renderAt(`/analysis/${ANALYSIS_ID}/run`);
    expect(await screen.findByText("Agents are researching your market")).toBeInTheDocument();
    spy.mockImplementation(() =>
      Promise.resolve(new Response(JSON.stringify({ error: { code: "analysis_not_found", message: "Analysis not found." } }), { status: 404 })));
    await waitFor(() => expect(screen.getByText("Could not load the analysis")).toBeInTheDocument(), { timeout: 3000 });
  });
});
