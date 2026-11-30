import { BrowserRouter as Router, Routes, Route, Navigate } from "react-router-dom";
import { useEffect, lazy, Suspense } from "react";
import ProtectedRoute from "./pages/ProtectedRoute.jsx";
import { AuthProvider } from "./pages/AuthContext.jsx";
import { API_BASE_URL } from "./config";

const Hero = lazy(() => import("./pages/hero.jsx"));
const LoginRegisterPage = lazy(() => import("./pages/login.jsx"));
const TabLayout = lazy(() => import("./pages/TabLayout.jsx"));
const ProfilePage = lazy(() => import("./pages/profilepage.jsx"));

const PageLoader = () => (
  <div className="min-h-screen bg-slate-50 flex items-center justify-center">
    <div className="w-8 h-8 border-4 border-blue-600 border-t-transparent rounded-full animate-spin" />
  </div>
);

function App() {
  useEffect(() => {
    fetch(`${API_BASE_URL}/`)
      .then((res) => res.json())
      .catch((err) => console.error("Fetch error:", err));
  }, []);

  return (
    <Router>
      <AuthProvider>
        <Suspense fallback={<PageLoader />}>
          <Routes>
            <Route path="/" element={<Hero />} />
            <Route path="/login" element={<LoginRegisterPage initialSignUp={false} />} />
            <Route path="/signup" element={<LoginRegisterPage initialSignUp={true} />} />

            <Route
              path="/app"
              element={
                <ProtectedRoute>
                  <TabLayout />
                </ProtectedRoute>
              }
            />

            {/* ✅ Optional: Redirect old "/input" path to new "/app" */}
            <Route path="/input" element={<Navigate to="/app" replace />} />

            <Route
            path="/profile/:id"
            element={
              <ProtectedRoute>
                <ProfilePage />
              </ProtectedRoute>
            }
          />
          </Routes>
        </Suspense>
      </AuthProvider>
    </Router>
  );
}

export default App;
