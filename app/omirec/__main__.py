from .main import main

if __name__ == "__main__":  # heavy jobs run in child processes, which must not start a second app
    main()
