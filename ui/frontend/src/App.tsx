import { Route, Routes } from "react-router-dom";
import { Layout } from "./components/Layout";
import { BotDetail } from "./pages/BotDetail";
import { BotStatusPage } from "./pages/BotStatus";
import { Dashboard } from "./pages/Dashboard";
import { OrderLog } from "./pages/OrderLog";
import { SettingsPage } from "./pages/Settings";
import { Terminal } from "./pages/Terminal";

export default function App() {
  return (
    <Layout>
      <Routes>
        <Route path="/" element={<Dashboard />} />
        <Route path="/orders" element={<OrderLog />} />
        <Route path="/status" element={<BotStatusPage />} />
        <Route path="/detail" element={<BotDetail />} />
        <Route path="/terminal" element={<Terminal />} />
        <Route path="/settings" element={<SettingsPage />} />
      </Routes>
    </Layout>
  );
}
