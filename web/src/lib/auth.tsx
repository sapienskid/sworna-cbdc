import * as React from "react";
import { api, registerUnauthorizedHandler, setToken, type AuthUser, type LoginResponse } from "@/lib/api";

interface AuthState {
  user: AuthUser | null;
  loading: boolean;
}

const AuthContext = React.createContext<{
  user: AuthUser | null;
  loading: boolean;
  login: (username: string, password: string) => Promise<LoginResponse>;
  logout: () => void;
}>({ user: null, loading: true, login: async () => ({ token: "", role: "customer", username: "", bank_code: null, account_number: null }), logout: () => {} });

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [state, setState] = React.useState<AuthState>({ user: null, loading: true });

  React.useEffect(() => {
    registerUnauthorizedHandler(() => setState({ user: null, loading: false }));
    if (!localStorage.getItem("sworna_token")) {
      setState({ user: null, loading: false });
      return () => registerUnauthorizedHandler(null);
    }
    api
      .me()
      .then((user) => setState({ user, loading: false }))
      .catch(() => setState({ user: null, loading: false }));
    return () => registerUnauthorizedHandler(null);
  }, []);

  const login = async (username: string, password: string) => {
    const user = await api.login(username, password);
    setToken(user.token);
    setState({ user, loading: false });
    return user;
  };

  const logout = () => {
    setToken(null);
    setState({ user: null, loading: false });
  };

  return (
    <AuthContext.Provider value={{ user: state.user, loading: state.loading, login, logout }}>
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth() {
  return React.useContext(AuthContext);
}