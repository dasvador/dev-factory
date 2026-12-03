# Tech Stack Selection Guide

## Basic Principles

**Existing Projects**:
- Use the project's existing tech stack as-is
- Example: If it's a Flutter project, keep using Flutter

**New Projects (when no tech stack exists)**:
- Mobile: Use Flutter by default
- Web: Use Next.js by default
- Backend/API: Use Python by default
- If the ticket description specifies a different tech stack, prioritize that

## How to Identify the Tech Stack

### Frontend
- `pubspec.yaml` → Flutter (Mobile)
- `"next"` in `package.json` → Next.js (Web)

### Backend
- `requirements.txt`, `pyproject.toml` → Python
- `package.json` (when not frontend) → Node.js
- `pom.xml`, `build.gradle` → Java
- `go.mod` → Go
