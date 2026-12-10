import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import App from "./App";
import { fusedTitleBar } from "./platform";
import "./styles.css";

document.documentElement.classList.toggle("mac-titlebar", fusedTitleBar);

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
