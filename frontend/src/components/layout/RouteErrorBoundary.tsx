import { Component, type ErrorInfo, type ReactNode } from "react";

import { ErrorState } from "@/components/ui/state-panel";

interface Props {
  children: ReactNode;
}

interface State {
  error: Error | null;
}

/**
 * Contains a render error to the page that threw it, so one broken view never
 * blanks the whole workstation. Callers key it by route so navigating resets it.
 */
export class RouteErrorBoundary extends Component<Props, State> {
  state: State = { error: null };

  static getDerivedStateFromError(error: Error): State {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    console.error("Page render failed", error, info.componentStack);
  }

  private reset = () => this.setState({ error: null });

  render() {
    if (this.state.error) {
      return (
        <div className="p-6">
          <ErrorState
            error={this.state.error}
            title="This page failed to render"
            onRetry={this.reset}
          />
        </div>
      );
    }
    return this.props.children;
  }
}
