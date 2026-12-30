
import threading
import time

class MockSerial:
    def __init__(self, *args, **kwargs):
        self.lock = threading.Lock()
        self.is_open = True
        self.response = b""
        self.commands = []

        # Initial simulated controller state
        self.wor_status = "I0F0S0Q0"

    def write(self, data):
        command = data.decode("ascii").strip().lstrip(">").upper()


        with self.lock:
            if not self.is_open:
                raise OSError("Mock serial port is closed")

            self.commands.append(command)

            print(f"{time.monotonic():.6f} | TX: {command}")

            if command == "S":
                self.wor_status = "I0F0S0Q0"

            elif command == "PQ":
                self.wor_status = "I0F2S1Q2"

            elif command == "OQ":
                self.wor_status = "I0F6S1Q6"

            responses = {
                "X": "SPECTRA-SY 3.68",
                "WOR": self.wor_status,
                "CG": "temp. CG  36 d",
                "IF1": "IF1 10 00 00 00",
                "IF2": "IF2 00 00 00 00",
            }

            response = responses.get(command, "OK")
            self.response = ("\r\n" + response).encode("ascii")

        print(f"MOCK: {command} -> {response}")
        return len(data)

    def readall(self):
        with self.lock:
            data = self.response
            self.response = b""
            return data

    def close(self):
        with self.lock:
            self.is_open = False
            print("MOCK: Connection closed")
