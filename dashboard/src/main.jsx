import React from "react";
import { createRoot } from "react-dom/client";
import { App } from "./App.jsx";
import { SessionGate } from "./SessionGate.jsx";
import "./styles.css";
import "./settings.css";
import "./account.css";
import "./login.css";

createRoot(document.getElementById("root")).render(
  <React.StrictMode>
    {import.meta.env.DEV ? <App /> : <SessionGate />}
  </React.StrictMode>,
);
