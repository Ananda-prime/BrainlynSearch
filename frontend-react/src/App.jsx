import React from 'react';
import { BrowserRouter, Navigate, Route, Routes } from 'react-router-dom';
import { AuthProvider, useAuth } from './context/AuthContext';
import { ThemeProvider } from './context/ThemeContext';
import AppShell from './components/AppShell';
import LandingPage from './pages/LandingPage';
import LoginPage from './pages/LoginPage';
import SearchPage from './pages/SearchPage';
import BatchScreenerPage from './pages/BatchScreenerPage';
import AnalyticsPage from './pages/AnalyticsPage';
import UsersPage from './pages/UsersPage';
import LocationsPage from './pages/LocationsPage';
import DeveloperApiPage from './pages/DeveloperApiPage';
import ReportSettingsPage from './pages/ReportSettingsPage';
import ReportViewerPage from './pages/ReportViewerPage';
import AdvocateManagementPage from './pages/AdvocateManagementPage';
import QcWorkbenchPage from './pages/QcWorkbenchPage';
import MyVerificationsPage from './pages/MyVerificationsPage';

function RoleRoute({ allowed, children }) {
  const { role } = useAuth();
  if (!allowed.includes(role)) {
    return <Navigate to="/app" replace />;
  }
  return children;
}

function ProtectedRoute({ children }) {
  const { user, loading } = useAuth();
  if (loading) {
    return (
      <div style={{ minHeight: '100vh', display: 'flex', alignItems: 'center', justifyContent: 'center', color: 'var(--text-secondary)' }}>
        Loading Watch Dog AI Workspace...
      </div>
    );
  }
  if (!user) return <Navigate to="/login" replace />;
  return children;
}

export default function App() {
  return (
    <ThemeProvider>
      <AuthProvider>
        <BrowserRouter>
          <Routes>
            <Route path="/" element={<LandingPage />} />
            <Route path="/login" element={<LoginPage />} />
            <Route
              element={
                <ProtectedRoute>
                  <AppShell />
                </ProtectedRoute>
              }
            >
              <Route path="/app" element={<SearchPage />} />
              <Route path="/screener" element={<BatchScreenerPage />} />
              <Route path="/analytics" element={<AnalyticsPage />} />
              <Route path="/users" element={<UsersPage />} />
              <Route path="/locations" element={<LocationsPage />} />
              <Route path="/developer" element={<DeveloperApiPage />} />
              <Route path="/settings" element={<ReportSettingsPage />} />
              <Route path="/report" element={<ReportViewerPage />} />
              <Route path="/verifications" element={<MyVerificationsPage />} />
              <Route
                path="/advocates"
                element={
                  <RoleRoute allowed={['super_admin', 'qc_advocate_admin']}>
                    <AdvocateManagementPage />
                  </RoleRoute>
                }
              />
              <Route
                path="/qc-workbench"
                element={
                  <RoleRoute allowed={['super_admin', 'qc_advocate_admin', 'qc_advocate_user']}>
                    <QcWorkbenchPage />
                  </RoleRoute>
                }
              />
            </Route>
            <Route path="*" element={<Navigate to="/app" replace />} />
          </Routes>
        </BrowserRouter>
      </AuthProvider>
    </ThemeProvider>
  );
}
