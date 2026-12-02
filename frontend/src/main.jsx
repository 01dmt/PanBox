import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter } from "react-router-dom";
import App from "./App";
import AdminGate from "./components/AdminGate";
import "./styles.css";

createRoot(document.getElementById("root")).render(
  <StrictMode>
    <BrowserRouter>
      <AdminGate>
        <App />
      </AdminGate>
    </BrowserRouter>
  </StrictMode>,
);

