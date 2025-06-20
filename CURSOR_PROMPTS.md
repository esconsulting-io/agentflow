We just underwent a major refactor across both the backend and frontend and there are now TONS of issues.

Can you please review @FRONTEND_OVERVIEW.md , @ARCHITECTURE_OVERVIEW.md , @DESIGN_REQUIREMENTS.md , and @PYTHON_BEST_PRACTICES.md to get a sense for our requirements.

Then please look through the files starting with the frontend and check if we need to either a) correct the logic in the file or b) update the logic in the mardown file if it's outdated.

The goal of the refactor was to drastically simplify the codebase, make everything as extensible as possible, keep the structure intuitive and the codebase readable, and overall make the system more resilient, easier to build on, and less brittle.

Please start by getting a sense of the codebase and then come up with a plan to work through the frontend and backend to check everything is in working order and fix anything that is currently broken.

When testing the backend server, remember that main.py lives in the agent-server/app/ directory. Always check the directory you're in before running any terminal commands. Be sure to also run the command in the background and write the ouptut to a log file that you can then read after a brief sleep. This will allow you view the output without getting stuck.