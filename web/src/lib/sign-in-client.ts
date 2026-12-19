export interface SignInProfile {
  sub?: string;
  name?: string;
  nickname?: string;
  email?: string;
}

export interface SignInClient {
  loginWithRedirect(options: { appState: { returnTo: string }; authorizationParams?: { organization?: string } }): Promise<void>;
  handleRedirectCallback(url: string): Promise<{ appState?: unknown }>;
  checkSession(): Promise<void>;
  isAuthenticated(): Promise<boolean>;
  getTokenSilently(options?: { cacheMode?: "on" | "off" }): Promise<string | undefined>;
  getUser(): Promise<SignInProfile | undefined>;
  logout(options: { logoutParams: { returnTo: string } }): Promise<void>;
}
